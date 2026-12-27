import asyncio
import functools
import inspect
import logging
import threading
from collections import defaultdict, deque
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from ipaddress import IPv4Network
from typing import Literal, ParamSpec, TypeVar, overload
from uuid import UUID

import discord
from google.oauth2.credentials import Credentials
from sqlalchemy import Engine, String, and_, cast, desc, event, exists, func, not_, or_, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.engine import URL
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

# from sqlalchemy.orm import Session as ALSession
from sqlalchemy.orm import joinedload, scoped_session, sessionmaker
from sqlalchemy.orm.scoping import ScopedSession
from sqlmodel import Session, SQLModel, col, create_engine, delete, select, update

from starlib.exceptions import *
from starlib.settings import get_settings, is_production
from starlib.utils import convert_tz, nowtz

from .cache import CacheStore
from .credential_map import REQUIRED_FIELDS
from .enums import *
from .models import *
from .rpg import *

log = logging.getLogger(__name__)


def _log_db_error(action: str, exc: BaseException) -> None:
    """只記錯誤種類與限制名稱：例外訊息附 SQL 參數與資料庫回的原文。完整例外照原樣往外丟，由呼叫端記錄。"""
    orig = getattr(exc, "orig", None)
    constraint = getattr(getattr(orig, "diag", None), "constraint_name", None)
    # 值直接寫進樣板：AI 情境的紀錄只留樣板，這三樣都不含資料
    log.error(f"{action}: {type(orig or exc).__name__} constraint={constraint}")


T = TypeVar("T")
P = ParamSpec("P")


# session.info 的 key：交易裡有已 flush 的寫入或取了鎖，方法結束時不能自動結束交易
_KEEP_TRANSACTION = "keep_transaction"
# 每個 thread 目前在幾層 repository 方法裡；只有最外層結束時才收掉交易
_call_depth = threading.local()


def _transaction_boundary(func: Callable) -> Callable:
    """包裝 repository 的公開方法：

    - 拋出 SQLAlchemyError 時 rollback，scoped session 不會卡在失敗的 transaction。
    - 最外層的方法結束時結束唯讀交易，連線不會停在 idle in transaction 握著讀過的表的鎖。
    """

    @functools.wraps(func)
    def wrapper(self: BaseRepository, *args, **kwargs):
        depth = getattr(_call_depth, "value", 0)
        _call_depth.value = depth + 1
        try:
            return func(self, *args, **kwargs)
        except SQLAlchemyError:
            self.session.rollback()
            raise
        finally:
            _call_depth.value = depth
            if depth == 0:
                self._end_read_transaction()

    return wrapper


def _wrap_public_methods(cls: type) -> None:
    for name, attr in list(vars(cls).items()):
        if not name.startswith("_") and inspect.isfunction(attr):
            setattr(cls, name, _transaction_boundary(attr))


def _keep_after_flush(session: Session, flush_context) -> None:
    session.info[_KEEP_TRANSACTION] = True


def _clear_keep_on_end(session: Session, transaction) -> None:
    if transaction.parent is None:
        session.info.pop(_KEEP_TRANSACTION, None)


class BaseRepository:
    """資料庫存取的基底類別。

    公開方法都會被自動包裝（見 `_transaction_boundary`）：bot 的 event loop thread 會一直持有同一個 scoped session，
    讀完不結束交易就會停在 idle in transaction，擋住 ALTER 之類要拿表鎖的操作，所以最外層方法結束時，
    交易若只有讀取就 commit 掉（不 expire 已載入的物件）。有未 flush 或已 flush 未 commit 的寫入、
    或呼叫過 `_keep_transaction_open()`（取 advisory／FOR UPDATE 鎖的方法）時保持交易，由呼叫端 commit 或 rollback。

    repository 方法以外開的交易（讀已 expire 物件的屬性、lazy load、直接用 `session`）：在有 event loop 的 thread 上，
    排到 loop 的下一輪照同樣的規則結束；沒有 loop 的 thread（executor）用完要自己呼叫 `release_session()`。
    `@contextmanager` 的方法在進入區塊前就回傳，包裝管不到區塊內，區塊要自己 commit 或 rollback。
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        _wrap_public_methods(cls)

    def __init__(self, engine: Engine, session_factory: Session | ScopedSession):
        self.engine = engine
        self._session_factory = session_factory
        self.cache = CacheStore()
        self._is_closed = False
        if isinstance(session_factory, ScopedSession):
            maker = session_factory.session_factory
            event.listen(maker, "after_flush", _keep_after_flush)
            event.listen(maker, "after_transaction_end", _clear_keep_on_end)
            event.listen(maker, "after_begin", self._end_later_if_outside_call)

    def _end_later_if_outside_call(self, session: Session, transaction, connection) -> None:
        """repository 方法以外開的交易，排到目前 thread 的 event loop 下一輪再結束；沒有 loop 時不處理。"""
        if getattr(_call_depth, "value", 0):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        loop.call_soon(self._end_read_transaction)

    def _keep_transaction_open(self) -> None:
        """目前的交易取了鎖或要跨方法延續，方法結束時不自動結束，直到 commit 或 rollback。"""
        self.session.info[_KEEP_TRANSACTION] = True

    def _end_read_transaction(self) -> None:
        """目前 thread 的交易若只有讀取就結束它，把連線還給連線池；固定單一 Session（測試）時什麼都不做。"""
        factory = self._session_factory
        if not isinstance(factory, ScopedSession) or not factory.registry.has():
            return
        session = factory()
        if (
            not session.in_transaction()
            or session.info.get(_KEEP_TRANSACTION)
            or session.new
            or session.dirty
            or session.deleted
        ):
            return
        expire_on_commit = session.expire_on_commit
        # 唯讀交易沒有東西要寫，commit 只是結束交易；不 expire，呼叫端拿到的物件之後讀屬性不必再查一次
        session.expire_on_commit = False
        try:
            session.commit()
        except SQLAlchemyError:
            # 這裡不往外丟，是唯一的紀錄；AI 情境由 log 端遮蔽
            log.exception("SQL: failed to end read transaction")
            session.rollback()
        finally:
            session.expire_on_commit = expire_on_commit

    @property
    def session(self) -> Session:
        if isinstance(self._session_factory, Session):
            return self._session_factory
        session = self._session_factory()
        if not session.is_active:
            # 前一次 flush 失敗後尚未 rollback，先復原再使用
            session.rollback()
        return session

    def release_session(self) -> None:
        """釋放目前 thread 的 session，把連線還給連線池。

        repository 方法結束時已會收掉唯讀交易；沒有 event loop 的 thread（executor）用完 sqldb 後仍要呼叫，
        收掉方法以外開的交易（lazy load、讀已 expire 的屬性、直接用 `session`）。
        固定單一 Session（測試）時什麼都不做。
        """
        if isinstance(self._session_factory, ScopedSession):
            self._session_factory.remove()

    def commit(self):
        try:
            self.session.commit()
        except SQLAlchemyError as e:
            _log_db_error("SQLAlchemy Commit Error", e)
            self.session.rollback()
            raise

    @overload
    def __getitem__(self, key: Literal[DBCacheType.DynamicVoiceRoom]) -> list[int] | None: ...
    @overload
    def __getitem__(
        self, key: Literal[DBCacheType.VoiceLog, NotifyChannelType.VoiceLog]
    ) -> dict[int, tuple[int, int | None]] | None: ...
    @overload
    def __getitem__(self, key: Literal[DBCacheType.TwitchCmd]) -> dict[int, dict[str, TwitchChatCommand]] | None: ...
    @overload
    def __getitem__(self, key: Literal[DBCacheType.DynamicVoiceLobby]) -> dict[int, DynamicVoiceLobby] | None: ...
    @overload
    def __getitem__(self, key: Literal[DBCacheType.VoiceTimeCounter]) -> list[int] | None: ...
    def __getitem__(self, key: DBCacheType | NotifyChannelType):
        """取得快取原始資料，若尚未初始化則回傳 None"""
        if isinstance(key, NotifyChannelType):
            key = DBCacheType.from_notify_channel(key)  # type: ignore[assignment]
        return self.cache.raw(key)  # type: ignore[arg-type]

    def __setitem__(self, key: DBCacheType | NotifyChannelType, value) -> None:
        if isinstance(key, NotifyChannelType):
            key = DBCacheType.from_notify_channel(key)  # type: ignore[assignment]
        if key:
            self.cache.load(key, value)  # type: ignore[arg-type]

    # * Base
    def add(self, db_obj):
        try:
            self.session.add(db_obj)
            self.session.commit()
        except SQLAlchemyError as e:
            _log_db_error("SQLAlchemy Add Error", e)
            self.session.rollback()
            raise

    def batch_add(self, db_obj_list: list):
        if db_obj_list:
            try:
                for db_obj in db_obj_list:
                    self.session.add(db_obj)
                self.session.commit()
            except SQLAlchemyError as e:
                _log_db_error("SQLAlchemy Batch Add Error", e)
                self.session.rollback()
                raise

    def merge(self, db_obj: T) -> T:
        try:
            obj = self.session.merge(db_obj)
            self.session.commit()
            return obj
        except SQLAlchemyError as e:
            _log_db_error("SQLAlchemy Merge Error", e)
            self.session.rollback()
            raise

    def batch_merge(self, db_obj_list: list[T]) -> list[T] | None:
        if db_obj_list:
            lst: list[T] = list()
            try:
                for db_obj in db_obj_list:
                    lst.append(self.session.merge(db_obj))
                self.session.commit()
                return lst
            except SQLAlchemyError as e:
                _log_db_error("SQLAlchemy Batch Merge Error", e)
                self.session.rollback()
                raise

    def delete(self, db_obj):
        try:
            self.session.delete(db_obj)
            self.session.commit()
        except SQLAlchemyError as e:
            _log_db_error("SQLAlchemy Delete Error", e)
            self.session.rollback()
            raise

    def expire(self, db_obj):
        # self.session.expunge(db_obj)
        self.session.expire(db_obj)

    def get(self, db_obj: T, primary_keys: tuple) -> T | None:
        return self.session.get(db_obj, primary_keys)

    def shutdown(self) -> None:
        """程式結束時釋放 SQL session 與連線池資源。"""
        if self._is_closed:
            return

        try:
            if isinstance(self._session_factory, ScopedSession):
                self._session_factory.remove()
            elif isinstance(self._session_factory, Session):
                self._session_factory.close()
        except Exception:
            log.exception("SQL shutdown: failed to close session")
        finally:
            self.engine.dispose()
            self._is_closed = True
            log.debug("SQL shutdown: session removed and engine disposed.")


# BaseRepository 自己的公開方法（get、add、merge…）也要包裝，__init_subclass__ 只處理子類別
_wrap_public_methods(BaseRepository)


class UserRepository(BaseRepository):
    # * User
    def get_dcuser(self, discord_id: int, with_registration: bool = False):
        stmt = select(DiscordUser).where(DiscordUser.discord_id == discord_id)
        if with_registration:
            stmt = stmt.options(joinedload(DiscordUser.registration))
        result = self.session.exec(stmt).one_or_none()
        return result or DiscordUser(discord_id=discord_id)

    def get_discord_identity(self, discord_id: int) -> DiscordIdentity | None:
        return self.session.get(DiscordIdentity, discord_id)

    def get_discord_ids_by_user(self, user_id: UUID) -> list[int]:
        """取得 bot 記錄中屬於同一個使用者 ID 的所有 Discord ID，由小到大排序。"""
        stmt = (
            select(DiscordIdentity.discord_id)
            .where(DiscordIdentity.user_id == user_id)
            .order_by(DiscordIdentity.discord_id)
        )
        return list(self.session.exec(stmt).all())

    def create_temporary_discord_identity(
        self, discord_id: int, user_id: UUID, checked_at: datetime
    ) -> DiscordIdentity:
        """寫入臨時 ID 的紀錄；同時有其他請求先寫入時以先寫入的為準，回傳實際存下的紀錄。"""
        stmt = (
            pg_insert(DiscordIdentity)
            .values(
                discord_id=discord_id,
                user_id=user_id,
                is_formal=False,
                username=None,
                roles=[],
                suspended=False,
                checked_at=checked_at,
            )
            .on_conflict_do_nothing(index_elements=["discord_id"])
        )
        self.session.exec(stmt)
        self.commit()
        return self.session.get(DiscordIdentity, discord_id, populate_existing=True)

    def save_discord_identity(self, identity: DiscordIdentity, *, merge_from: UUID | None = None) -> DiscordIdentity:
        """新增或更新紀錄；帶 merge_from 時先把該 ID 的資料併到 identity.user_id，兩者在同一個交易。"""
        try:
            if merge_from is not None and merge_from != identity.user_id:
                self.merge_user_data(merge_from, identity.user_id)
            saved = self.session.merge(identity)
            self.commit()
        except Exception:
            # 搬到一半的資料不能被之後同一個 session 的 commit 提交；SQLAlchemyError 以外的例外 decorator 不會 rollback
            self.session.rollback()
            raise
        return saved

    def merge_user_data(self, old_id: UUID, new_id: UUID) -> None:
        """
        把 old_id 底下的業務資料併到 new_id，用於臨時 ID 轉正式與域民合併。

        只在目前的交易內操作、不 commit，由呼叫端與紀錄更新一起提交；失敗時整筆 rollback。
        先對 old_id、new_id 取 advisory lock（依 UUID 排序，避免互相合併時死鎖），拿到鎖之後才讀資料，
        所以同時觸發的第二個合併會在第一個提交後看到空的 old_id，變成什麼都不做。
        規則見 docs/identity-migration-spec.md〈臨時轉正式與資料合併〉。
        """
        if old_id == new_id:
            return
        try:
            self._merge_user_data(old_id, new_id)
        except Exception:
            self.session.rollback()
            raise

    def _advisory_lock_user(self, user_id: UUID) -> None:
        """使用者層級的交易鎖，commit 或 rollback 時自動釋放；取 UUID 前 64 位當 key"""
        key = int.from_bytes(user_id.bytes[:8], "big", signed=True)
        self._keep_transaction_open()
        self.session.connection().execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})

    def _merge_user_data(self, old_id: UUID, new_id: UUID) -> None:
        for uid in sorted((old_id, new_id), key=lambda u: u.int):
            self._advisory_lock_user(uid)

        extra = {"old_id": str(old_id), "new_id": str(new_id)}

        # 歌單：全部搬過去，跟 new_id 同名的改名；歌曲與來源靠 playlist_id，不用動
        playlists = self.session.exec(
            select(MusicPlaylist.id, MusicPlaylist.name)
            .where(MusicPlaylist.user_id == old_id)
            .order_by(MusicPlaylist.id)
        ).all()
        new_names = set(self.session.exec(select(MusicPlaylist.name).where(MusicPlaylist.user_id == new_id)).all())
        taken = new_names | {name for _, name in playlists}
        renamed = 0
        for playlist_id, name in playlists:
            target = name
            if name in new_names:
                n = 2
                while True:
                    suffix = f" ({n})"
                    # 改名後也不能超過歌單名稱上限，否則之後加歌會被名稱檢查擋下
                    target = f"{name[: MAX_PLAYLIST_NAME_LENGTH - len(suffix)].rstrip()}{suffix}"
                    if target not in taken:
                        break
                    n += 1
                taken.add(target)
                renamed += 1
            self.session.exec(
                update(MusicPlaylist)
                .where(MusicPlaylist.id == playlist_id)
                .values(user_id=new_id, name=target, version=MusicPlaylist.version + 1)
            )

        # 一人一筆的資料：new_id 已經有就保留它那筆，old_id 的捨棄
        binding = self.session.exec(
            select(NetBirdBinding.group_id, NetBirdBinding.group_name).where(NetBirdBinding.user_id == old_id)
        ).first()
        if binding is not None:
            if (
                self.session.exec(select(NetBirdBinding.user_id).where(NetBirdBinding.user_id == new_id)).first()
                is None
            ):
                self.session.exec(update(NetBirdBinding).where(NetBirdBinding.user_id == old_id).values(user_id=new_id))
            else:
                # NetBird 上的群組不動，留 log 讓管理員自行整理
                log.warning(
                    "merge_user_data: discarded netbird binding",
                    extra={**extra, "group_id": binding[0], "group_name": binding[1]},
                )
                self.session.exec(delete(NetBirdBinding).where(NetBirdBinding.user_id == old_id))

        if self.session.exec(select(DriveShare.user_id).where(DriveShare.user_id == old_id)).first() is not None:
            if self.session.exec(select(DriveShare.user_id).where(DriveShare.user_id == new_id)).first() is None:
                self.session.exec(update(DriveShare).where(DriveShare.user_id == old_id).values(user_id=new_id))
            else:
                self.session.exec(delete(DriveShare).where(DriveShare.user_id == old_id))

        # 公開頁設定：一律以存續帳號為準，被併帳號的不搬
        self.session.exec(delete(PublicProfile).where(PublicProfile.user_id == old_id))

        # 外部帳號綁定：一個平台一人一筆
        new_platforms = set(
            self.session.exec(select(LinkedAccount.platform).where(LinkedAccount.user_id == new_id)).all()
        )
        if new_platforms:
            self.session.exec(
                delete(LinkedAccount).where(LinkedAccount.user_id == old_id, LinkedAccount.platform.in_(new_platforms))
            )
        self.session.exec(update(LinkedAccount).where(LinkedAccount.user_id == old_id).values(user_id=new_id))

        # 合併時其他指向 old_id 的 Discord 紀錄一起改指新 ID
        # roles、suspended、username 還是舊域民的值，checked_at 設得很早讓它們下次使用時就重查
        self.session.exec(
            update(DiscordIdentity)
            .where(DiscordIdentity.user_id == old_id)
            .values(user_id=new_id, checked_at=datetime.fromtimestamp(0, UTC))
        )

        log.info("merge_user_data: merged", extra={**extra, "playlists": len(playlists), "renamed": renamed})

    def get_netbird_binding(self, user_id: UUID) -> NetBirdBinding | None:
        """取得該使用者 ID 的 NetBird 綁定資料"""
        return self.session.get(NetBirdBinding, user_id)

    def get_linked_account(self, user_id: UUID, platform: PlatformType) -> LinkedAccount | None:
        """取得該使用者綁定的指定平台帳號"""
        stmt = select(LinkedAccount).where(LinkedAccount.user_id == user_id, LinkedAccount.platform == platform)
        return self.session.exec(stmt).one_or_none()

    def get_drive_share(self, user_id: UUID) -> DriveShare | None:
        return self.session.get(DriveShare, user_id)

    def remove_drive_share(self, user_id: UUID):
        existing = self.session.get(DriveShare, user_id)
        if existing:
            self.session.delete(existing)
            self.commit()

    def get_main_account(self, alternate_account):
        stmt = select(UserAccount.main_account).where(UserAccount.alternate_account == alternate_account)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_raw_registrations(self):
        stmt = select(DiscordRegistration)
        result = self.session.exec(stmt).all()
        return {i.guild_id: i.role_id for i in result}

    def get_registration(self, registrations_id: int):
        stmt = select(DiscordRegistration).where(DiscordRegistration.registrations_id == registrations_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_registration_by_guildid(self, guild_id: int):
        stmt = select(DiscordRegistration).where(DiscordRegistration.guild_id == guild_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def add_date(self, discord_id: int, target_date: date, name: str):
        """新增紀念日"""
        memorial_day = MemorialDay(discord_id=discord_id, target_date=target_date, name=name)
        self.session.add(memorial_day)
        self.session.commit()


class CurrencyRepository(BaseRepository):
    def get_coin(self, discord_id: int):
        """取得用戶擁有的貨幣數"""
        stmt = select(UserPoint).where(UserPoint.discord_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result if result is not None else UserPoint(discord_id=discord_id)

    def transfer_scoin(self, giver_id: int, given_id: int, amount: int) -> str | None:
        """轉移星塵
        :param giver_id: 給予點數者
        :param given_id: 被給予點數者
        :param amount: 轉移的點數數量
        :return: 成功回傳 None，失敗回傳錯誤訊息
        """
        session = self.session
        try:
            stmt = (
                update(UserPoint)
                .where(UserPoint.discord_id == giver_id, UserPoint.stardust >= amount)
                .values(stardust=UserPoint.stardust - amount)
            )
            if session.exec(stmt).rowcount == 0:
                session.rollback()
                return "星塵不足"

            stmt = (
                pg_insert(UserPoint)
                .values(discord_id=given_id, stardust=amount)
                .on_conflict_do_update(
                    index_elements=[UserPoint.discord_id], set_={"stardust": UserPoint.stardust + amount}
                )
            )
            session.exec(stmt)
            session.commit()
        except SQLAlchemyError:
            session.rollback()
            raise

    # def get_scoin_shop_item(self,item_uid:int):
    #     self.cursor.execute(f"SELECT * FROM `stardb_idbase`.`scoin_shop` WHERE `item_uid` = {item_uid};")
    #     record = self.cursor.fetchall()
    #     if record:
    #         return ShopItem(record[0])


class BetRepository(BaseRepository):
    def get_bet(self, bet_id: int):
        """取得指定的賭注資料"""
        stmt = select(Bet).where(Bet.bet_id == bet_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def place_bet(self, bet_id: int, discord_id: int, bet_option: int, bet_amount: int):
        user_bet = UserBet(
            discord_id=discord_id, bet_id=bet_id, bet_option=bet_option, bet_amount=bet_amount, bet_at=nowtz()
        )
        self.session.add(user_bet)
        self.session.commit()
        return user_bet

    def list_user_bets(self, discord_id: int, offset: int, limit: int) -> tuple[list[tuple[UserBet, Bet | None]], int]:
        """個人區用：該 Discord 的下注，依下注時間由新到舊；回傳 (該頁 (下注, 賭盤)，賭盤已不存在時為 None；總數)。"""
        total = self.session.exec(
            select(func.count()).select_from(UserBet).where(UserBet.discord_id == discord_id)
        ).one()
        stmt = (
            select(UserBet, Bet)
            .select_from(UserBet)
            .join(Bet, UserBet.bet_id == Bet.bet_id, isouter=True)
            .where(UserBet.discord_id == discord_id)
            .order_by(UserBet.bet_at.desc().nulls_last(), UserBet.bet_id.desc())
            .offset(offset)
            .limit(limit)
        )
        return [(u, b) for u, b in self.session.exec(stmt.execution_options(populate_existing=True)).all()], total


#     def create_bet(self,bet_id:int,title:str,pink:str,blue:str):
#         self.cursor.execute(f"USE `database`;")
#         self.cursor.execute(f'INSERT INTO `bet_data` VALUES(%s,%s,%s,%s,%s);',(bet_id,title,pink,blue,True))
#         self.connection.commit()

#     def update_bet(self,bet_id:int):
#         self.cursor.execute(f"USE `database`;")
#         self.cursor.execute(f"UPDATE `bet_data` SET IsOn = %s WHERE bet_id = %s;",(False,bet_id))
#         self.connection.commit()

#     def get_bet_total(self,bet_id:int):
#         self.cursor.execute(f"USE `stardb_user`;")
#         self.cursor.execute(f'SELECT SUM(money) FROM `user_bet` WHERE `bet_id` = %s AND `choice` = %s;',(bet_id,'pink'))
#         total_pink = self.cursor.fetchone()
#         self.cursor.execute(f'SELECT SUM(money) FROM `user_bet` WHERE `bet_id` = %s AND `choice` = %s;',(bet_id,'blue'))
#         total_blue = self.cursor.fetchone()
#         return [int(total_pink['SUM(money)'] or 0),int(total_blue['SUM(money)'] or 0)]

#     def get_bet_winner(self,bet_id:int,winner:str):
#         self.cursor.execute(f"USE `stardb_user`;")
#         self.cursor.execute(f'SELECT * FROM `user_bet` WHERE `bet_id` = %s AND `choice` = %s;',(bet_id,winner))
#         records = self.cursor.fetchall()
#         return records

#     def remove_bet(self,bet_id:int):
#         self.cursor.execute(f'DELETE FROM `stardb_user`.`user_bet` WHERE `bet_id` = %s;',(bet_id,))
#         self.cursor.execute(f'DELETE FROM `database`.`bet_data` WHERE `bet_id` = %s;',(bet_id,))
#         self.connection.commit()


class PetRepository(BaseRepository):
    def get_pet(self, discord_id: int):
        """取得寵物"""
        stmt = select(Pet).where(Pet.discord_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def create_user_pet(self, discord_id: int, pet_species: str, pet_name: str):
        try:
            pet = Pet(discord_id=discord_id, pet_species=pet_species, pet_name=pet_name, food=20)
            self.session.add(pet)
            self.session.commit()
        except IntegrityError:
            return "已經有寵物了喔"

    def remove_user_pet(self, discord_id: int):
        stmt = delete(Pet).where(Pet.discord_id == discord_id)
        self.session.exec(stmt)
        self.session.commit()


class NotifyRepository(BaseRepository):
    # * notify channel
    def add_notify_channel(
        self, guild_id: int, notify_type: NotifyChannelType, channel_id: int, role_id: int = None, message: str = None
    ):
        """設定自動通知頻道"""
        channel = NotifyChannel(
            guild_id=guild_id, notify_type=notify_type, channel_id=channel_id, role_id=role_id, message=message
        )
        self.session.merge(channel)
        self.session.commit()

        if DBCacheType.from_notify_channel(notify_type) == DBCacheType.VoiceLog:
            self.cache.voice_log.set(guild_id, (channel_id, role_id))

    def remove_notify_channel(self, guild_id: int, notify_type: NotifyChannelType):
        """移除自動通知頻道"""
        stmt = delete(NotifyChannel).where(NotifyChannel.guild_id == guild_id, NotifyChannel.notify_type == notify_type)
        self.session.exec(stmt)
        self.session.commit()

        if DBCacheType.from_notify_channel(notify_type) == DBCacheType.VoiceLog:
            self.cache.voice_log.delete(guild_id)

    def insert_notify_channel(
        self,
        guild_id: int,
        notify_type: NotifyChannelType,
        channel_id: int,
        role_id: int | None = None,
        message: str | None = None,
    ):
        """後台用：只新增不覆蓋的 add_notify_channel。

        Raises:
            DataExistError: 這個伺服器已設定過這個種類。
        """
        self.session.add(
            NotifyChannel(
                guild_id=guild_id, notify_type=notify_type, channel_id=channel_id, role_id=role_id, message=message
            )
        )
        try:
            self.session.commit()
        except IntegrityError as e:
            self.session.rollback()
            # 只有主鍵（unique violation, 23505）衝突才算已存在，其他約束錯誤照實往外拋
            if getattr(e.orig, "sqlstate", None) != "23505":
                raise
            raise DataExistError(original=e) from e

        if DBCacheType.from_notify_channel(notify_type) == DBCacheType.VoiceLog:
            self.cache.voice_log.set(guild_id, (channel_id, role_id))

    @staticmethod
    def _notify_channel_match(guild_id: int, notify_type: NotifyChannelType, original: dict[str, int | str | None]):
        """條件式寫入的 WHERE：主鍵加上 original 有的欄位，NULL 也能比對。"""
        conditions = [NotifyChannel.guild_id == guild_id, NotifyChannel.notify_type == notify_type]
        for field, value in original.items():
            conditions.append(getattr(NotifyChannel, field).is_not_distinct_from(value))
        return conditions

    def update_notify_channel_if(
        self,
        guild_id: int,
        notify_type: NotifyChannelType,
        original: dict[str, int | str | None],
        values: dict[str, int | str | None],
    ) -> int:
        """後台用：資料庫目前的值等於 original 才更新 values 裡的欄位（比對與寫入在同一條 SQL），回傳影響的列數，0 表示已被改過或刪除。

        original、values 的鍵是 channel_id、role_id、message 中該種類用得到的欄位，沒列出的欄位不比對也不動。
        """
        stmt = (
            update(NotifyChannel).where(*self._notify_channel_match(guild_id, notify_type, original)).values(**values)
        )
        count = self.session.exec(stmt).rowcount
        self.session.commit()

        if count and DBCacheType.from_notify_channel(notify_type) == DBCacheType.VoiceLog:
            row = self.get_notify_channel_fresh(guild_id, notify_type)
            if row is not None:
                self.cache.voice_log.set(guild_id, (row.channel_id, row.role_id))
        return count

    def delete_notify_channel_if(
        self, guild_id: int, notify_type: NotifyChannelType, original: dict[str, int | str | None]
    ) -> int:
        """後台用：資料庫目前的值等於 original（要含 channel_id，cache 的舊 key 取自它）才刪除，回傳影響的列數，0 表示已被改過或刪除。"""
        stmt = delete(NotifyChannel).where(*self._notify_channel_match(guild_id, notify_type, original))
        count = self.session.exec(stmt).rowcount
        self.session.commit()

        if count and DBCacheType.from_notify_channel(notify_type) == DBCacheType.VoiceLog:
            self.cache.voice_log.delete(guild_id)
        return count

    def get_notify_channel_fresh(self, guild_id: int, notify_type: NotifyChannelType):
        """後台用：get_notify_channel 加 populate_existing，讀得到其他 thread 剛寫入的值。"""
        statement = (
            select(NotifyChannel)
            .where(NotifyChannel.guild_id == guild_id, NotifyChannel.notify_type == notify_type)
            .execution_options(populate_existing=True)
        )
        return self.session.exec(statement).one_or_none()

    def get_notify_channel(self, guild_id: int, notify_type: NotifyChannelType):
        """取得自動通知頻道"""
        statement = select(NotifyChannel).where(
            NotifyChannel.guild_id == guild_id, NotifyChannel.notify_type == notify_type
        )
        result = self.session.exec(statement).one_or_none()
        return result

    def get_notify_channel_by_type(self, notify_type: NotifyChannelType):
        """取得自動通知頻道（依據通知種類）"""
        statement = select(NotifyChannel).where(NotifyChannel.notify_type == notify_type)
        result = self.session.exec(statement).all()
        return result

    def get_notify_channel_rawdict(self, notify_type: NotifyChannelType):
        """取得自動通知頻道（原始dict）"""
        statement = select(NotifyChannel).where(NotifyChannel.notify_type == notify_type)
        result = self.session.exec(statement).all()
        return {data.guild_id: (data.channel_id, data.role_id) for data in result}

    def get_notify_channel_all(self, guild_id: str):
        """取得伺服器的所有自動通知頻道"""
        statement = select(NotifyChannel).where(NotifyChannel.guild_id == guild_id)
        result = self.session.exec(statement).all()
        return result

    def get_dashboard_notifies(self, guild_id: int):
        """後台一覽用：伺服器的所有頻道通知，以及社群推播（附帳號名稱，缺 Community 的孤兒列也列出，名稱為 None）。

        加 populate_existing，讀得到指令在其他 thread 剛寫入的值。
        """
        channels = self.session.exec(
            select(NotifyChannel).where(NotifyChannel.guild_id == guild_id).execution_options(populate_existing=True)
        ).all()
        communities = self.session.exec(
            select(NotifyCommunity, Community)
            .join(
                Community,
                and_(NotifyCommunity.community_id == Community.id, NotifyCommunity.community_type == Community.type),
                isouter=True,
            )
            .where(NotifyCommunity.guild_id == guild_id)
            .execution_options(populate_existing=True)
        ).all()
        return channels, communities

    # * notify community
    def add_notify_community(
        self,
        notify_type: NotifyCommunityType,
        community_id: str,
        guild_id: int,
        channel_id: int,
        role_id: int | None = None,
        message: str | None = None,
        cache_time: datetime | None = None,
    ):
        """設定社群通知"""
        community = NotifyCommunity(
            notify_type=notify_type,
            community_id=str(community_id),
            community_type=PlatformType.from_notify(notify_type),
            guild_id=guild_id,
            channel_id=channel_id,
            role_id=role_id,
            message=message,
        )
        self.session.merge(community)
        self.session.commit()

        # 新增快取
        if cache_time:
            cache = CommunityCache(community_id=community_id, notify_type=notify_type, value=cache_time)
            try:
                self.session.add(cache)
                self.session.commit()
            except IntegrityError:
                self.session.rollback()

    def insert_notify_communities(
        self,
        community: Community,
        notify_types: list[NotifyCommunityType],
        guild_id: int,
        channel_id: int,
        role_id: int | None = None,
        message: str | None = None,
        cache_time: datetime | None = None,
    ):
        """批次新增同一個帳號的社群推播，只新增不覆蓋，寫入 NotifyCommunity、Community、CommunityCache，一個交易完成。

        Raises:
            NotifyCommunityExistsError: 任一種類已存在，一筆都不寫入，附上全部已存在的種類。
        """
        existing = self._existing_notify_communities(community, notify_types, guild_id)
        if existing:
            raise NotifyCommunityExistsError(existing)

        for notify_type in notify_types:
            self.session.add(
                NotifyCommunity(
                    notify_type=notify_type,
                    community_id=community.id,
                    community_type=community.type,
                    guild_id=guild_id,
                    channel_id=channel_id,
                    role_id=role_id,
                    message=message,
                )
            )
        self.session.merge(community)
        if cache_time is not None:
            for notify_type in notify_types:
                # 帳號已被其他伺服器訂閱時快取已存在，不算衝突
                self.session.exec(
                    pg_insert(CommunityCache)
                    .values(community_id=community.id, notify_type=notify_type, value=cache_time)
                    .on_conflict_do_nothing()
                )
        try:
            self.session.commit()
        except IntegrityError as e:
            # 只當作 SELECT 之後被別人搶先寫入的後備
            self.session.rollback()
            raise NotifyCommunityExistsError(
                self._existing_notify_communities(community, notify_types, guild_id)
            ) from e

    def _existing_notify_communities(
        self, community: Community, notify_types: list[NotifyCommunityType], guild_id: int
    ) -> list[NotifyCommunityType]:
        stmt = (
            select(NotifyCommunity.notify_type)
            .where(
                NotifyCommunity.community_id == community.id,
                NotifyCommunity.community_type == community.type,
                NotifyCommunity.guild_id == guild_id,
                NotifyCommunity.notify_type.in_(notify_types),  # pyright: ignore[reportAttributeAccessIssue]
            )
            .execution_options(populate_existing=True)
        )
        return sorted(self.session.exec(stmt).all())

    @staticmethod
    def _notify_community_match(
        notify_type: NotifyCommunityType, community_id: str, guild_id: int, original: dict[str, int | str | None]
    ):
        """條件式寫入的 WHERE：主鍵加上 original 有的欄位，NULL 也能比對。"""
        conditions = [
            NotifyCommunity.notify_type == notify_type,
            NotifyCommunity.community_id == community_id,
            NotifyCommunity.community_type == PlatformType.from_notify(notify_type),
            NotifyCommunity.guild_id == guild_id,
        ]
        for field, value in original.items():
            conditions.append(getattr(NotifyCommunity, field).is_not_distinct_from(value))
        return conditions

    def update_notify_community_if(
        self,
        notify_type: NotifyCommunityType,
        community_id: str,
        guild_id: int,
        original: dict[str, int | str | None],
        values: dict[str, int | str | None],
    ) -> int:
        """後台用：目前的值等於 original 才更新 values 的欄位（頻道、身分組、自訂文字），回傳影響的列數，0 表示已被改過或刪除。"""
        stmt = (
            update(NotifyCommunity)
            .where(*self._notify_community_match(notify_type, community_id, guild_id, original))
            .values(**values)
        )
        count = self.session.exec(stmt).rowcount
        self.session.commit()
        return count

    def delete_notify_community_if(
        self, notify_type: NotifyCommunityType, community_id: str, guild_id: int, original: dict[str, int | str | None]
    ) -> int:
        """後台用：目前的值等於 original 才刪除，成功後做跟 remove_notify_community 相同的清理，回傳影響的列數。"""
        stmt = delete(NotifyCommunity).where(
            *self._notify_community_match(notify_type, community_id, guild_id, original)
        )
        count = self.session.exec(stmt).rowcount
        self.session.commit()
        if count:
            self._cleanup_community(notify_type, community_id)
        return count

    def get_notify_community_fresh(self, notify_type: NotifyCommunityType, community_id: str, guild_id: int):
        """後台用：讀出該筆推播目前的值（populate_existing），不存在回 None。"""
        stmt = (
            select(NotifyCommunity)
            .where(
                NotifyCommunity.notify_type == notify_type,
                NotifyCommunity.community_id == community_id,
                NotifyCommunity.community_type == PlatformType.from_notify(notify_type),
                NotifyCommunity.guild_id == guild_id,
            )
            .execution_options(populate_existing=True)
        )
        return self.session.exec(stmt).one_or_none()

    def remove_notify_community(self, notify_type: NotifyCommunityType, community_id: str, guild_id: int | None = None):
        """移除社群通知，同時判斷移除相關資料"""
        if guild_id is None:
            statement = delete(NotifyCommunity).where(
                NotifyCommunity.notify_type == notify_type, NotifyCommunity.community_id == community_id
            )
        else:
            statement = delete(NotifyCommunity).where(
                NotifyCommunity.notify_type == notify_type,
                NotifyCommunity.community_id == community_id,
                NotifyCommunity.guild_id == guild_id,
            )
        self.session.exec(statement)
        self.session.commit()
        self._cleanup_community(notify_type, community_id)

    def _cleanup_community(self, notify_type: NotifyCommunityType, community_id: str):
        """移除推播後的清理：該種類已沒人訂閱就刪該種類的輪詢快取；整個平台都沒人訂閱再刪帳號資料與 YouTube 推播紀錄。

        每個 DELETE 都帶 NOT EXISTS，判斷與刪除在同一條 SQL，不會刪掉清理期間剛被別人新增的推播所需的資料。
        """
        platform = PlatformType.from_notify(notify_type)
        if platform is None:
            return

        type_subscribed = exists().where(
            NotifyCommunity.notify_type == notify_type, NotifyCommunity.community_id == community_id
        )
        self.session.exec(
            delete(CommunityCache).where(
                CommunityCache.community_id == community_id, CommunityCache.notify_type == notify_type, ~type_subscribed
            )
        )

        platform_subscribed = exists().where(
            NotifyCommunity.community_type == platform, NotifyCommunity.community_id == community_id
        )
        self.session.exec(
            delete(Community).where(Community.id == community_id, Community.type == platform, ~platform_subscribed)
        )
        if platform == PlatformType.Google:
            self.session.exec(delete(PushRecord).where(PushRecord.channel_id == community_id, ~platform_subscribed))

        self.session.commit()

    def get_notify_community(self, notify_type: NotifyCommunityType):
        """取得社群通知（依據社群）"""
        statement = select(NotifyCommunity).where(NotifyCommunity.notify_type == notify_type)
        result = self.session.exec(statement).all()
        return result

    def get_notify_community_rawlist(self, notify_type: NotifyCommunityType):
        """取得自動通知頻道（原始list）"""
        statement = select(NotifyCommunity.community_id).where(NotifyCommunity.notify_type == notify_type).distinct()
        result = self.session.exec(statement).all()
        return result

    def get_notify_community_guild(self, notify_type: NotifyCommunityType, community_id: str):
        """取得指定社群的所有通知"""
        notify_type = NotifyCommunityType(notify_type)
        statement = select(
            NotifyCommunity.guild_id, NotifyCommunity.channel_id, NotifyCommunity.role_id, NotifyCommunity.message
        ).where(NotifyCommunity.notify_type == notify_type.value, NotifyCommunity.community_id == community_id)
        return self.session.exec(statement).all()

    def get_notify_community_user_byid(self, notify_type: NotifyCommunityType, community_id: str, guild_id: int):
        """取得伺服器內的指定社群通知"""
        statement = (
            select(NotifyCommunity)
            .join(
                Community,
                and_(NotifyCommunity.community_id == Community.id, NotifyCommunity.community_type == Community.type),
            )
            .where(
                NotifyCommunity.notify_type == notify_type,
                Community.id == community_id,
                NotifyCommunity.guild_id == guild_id,
            )
        )
        result = self.session.exec(statement).one_or_none()
        return result

    def get_notify_community_user_byname(
        self, notify_type: NotifyCommunityType, community_username: str, guild_id: int
    ):
        """取得伺服器內的指定社群通知"""
        statement = (
            select(NotifyCommunity)
            .join(
                Community,
                and_(NotifyCommunity.community_id == Community.id, NotifyCommunity.community_type == Community.type),
            )
            .where(
                NotifyCommunity.notify_type == notify_type,
                Community.username == community_username,
                NotifyCommunity.guild_id == guild_id,
            )
        )
        result = self.session.exec(statement).one_or_none()
        return result

    def get_notify_community_userlist(self, notify_type: NotifyCommunityType):
        """取得指定類型的社群通知清單"""
        statement = select(NotifyCommunity.community_id).distinct().where(NotifyCommunity.notify_type == notify_type)
        result = self.session.exec(statement).all()
        return result

    def get_notify_community_list(self, notify_type: NotifyCommunityType, guild_id: int):
        """取得伺服器內指定種類的所有通知"""
        statement = (
            select(NotifyCommunity, Community)
            .join(
                Community,
                and_(NotifyCommunity.community_id == Community.id, NotifyCommunity.community_type == Community.type),
            )
            .where(NotifyCommunity.notify_type == notify_type, NotifyCommunity.guild_id == guild_id)
        )
        result = self.session.exec(statement).all()
        return result

    def get_notify_community_count(self, notify_type: NotifyCommunityType, community_id: str):
        """取得指定通知的數量"""
        statement = select(func.count()).where(
            NotifyCommunity.notify_type == notify_type, NotifyCommunity.community_id == community_id
        )
        result = self.session.exec(statement).one()
        return result

    def get_community_by_notify(self, notify: NotifyCommunity):
        """取得指定通知的社群資料"""
        statement = select(Community).where(
            Community.id == notify.community_id, Community.type == notify.community_type
        )
        result = self.session.exec(statement).one()
        return result

    def update_community_name(self, platform_type: PlatformType, community_id: str, username: str, display_name: str):
        """更新社群名稱"""
        stmt = select(Community).where(Community.id == community_id, Community.type == platform_type)
        community = self.session.exec(stmt).one_or_none()
        if community and (community.username != username or community.display_name != display_name):
            community.username = username
            community.display_name = display_name
            self.session.merge(community)

    def get_expiring_push_records(self):
        refresh_time = datetime.now() + timedelta(hours=12)
        statement = select(PushRecord).where(PushRecord.expire_at < refresh_time)
        result = self.session.exec(statement).all()
        return result

    def get_push_record(self, ytchannel_id: str):
        """取得推播紀錄"""
        stmt = select(PushRecord).where(PushRecord.channel_id == ytchannel_id)
        result = self.session.exec(stmt).one_or_none()
        return result or PushRecord(channel_id=ytchannel_id)

    def remove_push_record(self, ytchannel_id: str):
        """移除推播紀錄"""
        stmt = delete(PushRecord).where(PushRecord.channel_id == ytchannel_id)
        self.session.exec(stmt)
        self.session.commit()


class DynamicVoiceRepository(BaseRepository):
    def _sync_lobby_cache(self, guild_id: int, old_channel_id: int | None, lobby: DynamicVoiceLobby | None):
        """讓 cache 裡這個伺服器只剩一個大廳 key：先刪舊的，再設新的（lobby 為 None 只刪）。

        cache 存與 session 無關的 transient instance：session 是 expire_on_commit，
        web thread 寫入後 session 被釋放，若存 session 內的 instance，bot 讀屬性會拋 DetachedInstanceError。
        """
        if old_channel_id is not None and (lobby is None or old_channel_id != lobby.channel_id):
            self.cache.dynamic_voice_lobby.delete(old_channel_id)
        if lobby is not None:
            self.cache.dynamic_voice_lobby.set(
                lobby.channel_id,
                DynamicVoiceLobby(
                    guild_id=guild_id, channel_id=lobby.channel_id, default_room_name=lobby.default_room_name
                ),
            )

    def add_dynamic_voice_lobby(self, guild_id: int, channel_id: int, default_room_name: str | None = None):
        """新增或覆蓋動態語音大廳，換大廳時舊頻道立即停止開房"""
        old = self.get_dynamic_voice_lobby_fresh(guild_id)
        old_channel_id = old.channel_id if old is not None else None
        self.session.merge(
            DynamicVoiceLobby(guild_id=guild_id, channel_id=channel_id, default_room_name=default_room_name)
        )
        self.session.commit()
        self._sync_lobby_cache(
            guild_id,
            old_channel_id,
            DynamicVoiceLobby(guild_id=guild_id, channel_id=channel_id, default_room_name=default_room_name),
        )

    def insert_dynamic_voice_lobby(self, guild_id: int, channel_id: int, default_room_name: str | None = None):
        """後台用：只新增不覆蓋的 add_dynamic_voice_lobby。

        Raises:
            DataExistError: 這個伺服器已設定過大廳。
        """
        self.session.add(
            DynamicVoiceLobby(guild_id=guild_id, channel_id=channel_id, default_room_name=default_room_name)
        )
        try:
            self.session.commit()
        except IntegrityError as e:
            self.session.rollback()
            # 只有主鍵（unique violation, 23505）衝突才算已存在，其他約束錯誤照實往外拋
            if getattr(e.orig, "sqlstate", None) != "23505":
                raise
            raise DataExistError(original=e) from e
        self._sync_lobby_cache(
            guild_id,
            None,
            DynamicVoiceLobby(guild_id=guild_id, channel_id=channel_id, default_room_name=default_room_name),
        )

    @staticmethod
    def _dynamic_voice_lobby_match(guild_id: int, original: dict[str, int | str | None]):
        """條件式寫入的 WHERE：主鍵加上 original 有的欄位（channel_id、default_room_name），NULL 也能比對。"""
        conditions = [DynamicVoiceLobby.guild_id == guild_id]
        for field, value in original.items():
            conditions.append(getattr(DynamicVoiceLobby, field).is_not_distinct_from(value))
        return conditions

    def update_dynamic_voice_lobby_if(
        self, guild_id: int, original: dict[str, int | str | None], values: dict[str, int | str | None]
    ) -> int:
        """後台用：資料庫目前的值等於 original 才更新 values 裡的欄位（比對與寫入在同一條 SQL），回傳影響的列數，0 表示已被改過或刪除。

        original、values 的鍵是資料表欄位 channel_id、default_room_name；original 要含 channel_id。
        條件式寫入成功代表 DB 當下的 channel_id 就是 original 的值，cache 要刪的舊 key 直接取它，不另外事前讀取（會有競態）。
        """
        stmt = update(DynamicVoiceLobby).where(*self._dynamic_voice_lobby_match(guild_id, original)).values(**values)
        count = self.session.exec(stmt).rowcount
        self.session.commit()

        if count:
            new = self.get_dynamic_voice_lobby_fresh(guild_id)
            if new is not None:
                self._sync_lobby_cache(guild_id, int(original["channel_id"]), new)
        return count

    def delete_dynamic_voice_lobby_if(self, guild_id: int, original: dict[str, int | str | None]) -> int:
        """後台用：資料庫目前的值等於 original（要含 channel_id，cache 的舊 key 取自它）才刪除，回傳影響的列數，0 表示已被改過或刪除。"""
        stmt = delete(DynamicVoiceLobby).where(*self._dynamic_voice_lobby_match(guild_id, original))
        count = self.session.exec(stmt).rowcount
        self.session.commit()

        if count:
            self._sync_lobby_cache(guild_id, int(original["channel_id"]), None)
        return count

    def get_dynamic_voice_lobby_fresh(self, guild_id: int):
        """後台用：get_dynamic_voice_lobby 加 populate_existing，讀得到其他 thread 剛寫入的值。"""
        statement = (
            select(DynamicVoiceLobby)
            .where(DynamicVoiceLobby.guild_id == guild_id)
            .execution_options(populate_existing=True)
        )
        return self.session.exec(statement).one_or_none()

    def get_dynamic_voice_rooms_fresh(self, guild_id: int):
        """後台用：該伺服器的動態房間紀錄（populate_existing）。"""
        statement = (
            select(DynamicVoice).where(DynamicVoice.guild_id == guild_id).execution_options(populate_existing=True)
        )
        return list(self.session.exec(statement).all())

    def get_all_dynamic_voice_lobby(self):
        """取得目前所有的動態語音大廳"""
        statement = select(DynamicVoiceLobby)
        result = self.session.exec(statement).all()
        return {i.channel_id: i for i in result}

    def get_dynamic_voice_lobby(self, guild_id: int):
        """取得指定伺服器的動態語音大廳"""
        statement = select(DynamicVoiceLobby).where(DynamicVoiceLobby.guild_id == guild_id)
        result = self.session.exec(statement).one_or_none()
        return result

    def remove_dynamic_voice_lobby(self, guild_id: int):
        """移除動態語音大廳"""
        # 用 fresh 讀舊值：本 thread 的 session 可能還留著網頁改之前的舊值，不 fresh 會刪錯 cache key
        lobby = self.get_dynamic_voice_lobby_fresh(guild_id)
        old_channel_id = lobby.channel_id if lobby is not None else None
        stmt = delete(DynamicVoiceLobby).where(DynamicVoiceLobby.guild_id == guild_id)
        self.session.exec(stmt)
        self.session.commit()
        self._sync_lobby_cache(guild_id, old_channel_id, None)

    def get_all_dynamic_voice(self):
        """取得目前所有的動態語音"""
        statement = select(DynamicVoice.channel_id)
        result = self.session.exec(statement).all()
        return result

    def add_dynamic_voice(self, channel_id, creator_id, guild_id):
        """設定動態語音"""
        voice = DynamicVoice(channel_id=channel_id, creator_id=creator_id, guild_id=guild_id)
        self.session.add(voice)
        self.session.commit()
        self.cache.dynamic_voice_room.add(channel_id)

    def remove_dynamic_voice(self, channel_id):
        """移除動態語音"""
        stmt = delete(DynamicVoice).where(DynamicVoice.channel_id == channel_id)
        self.session.exec(stmt)
        self.session.commit()
        self.cache.dynamic_voice_room.discard(channel_id)

    def batch_remove_dynamic_voice(self, channel_ids: list[int]):
        """批次移除動態語音"""
        if not channel_ids:
            return
        stmt = delete(DynamicVoice).where(DynamicVoice.channel_id.in_(channel_ids))
        self.session.exec(stmt)
        self.session.commit()
        for channel_id in channel_ids:
            self.cache.dynamic_voice_room.discard(channel_id)


class TicketRepository(BaseRepository):
    def get_all_ticket_lobbys(self):
        """bot 啟動載入開單 view 用：不含已移除的大廳。"""
        stmt = select(TicketChannelLobby).where(TicketChannelLobby.removed_at.is_(None))
        result = self.session.exec(stmt).all()
        return result

    def delete_ticket_lobby(self, channel_id: int):
        stmt = delete(TicketChannelLobby).where(TicketChannelLobby.channel_id == channel_id)
        self.session.exec(stmt)
        self.session.commit()

    def get_ticket_channel(self, channel_id: int):
        stmt = select(TicketChannel).where(TicketChannel.channel_id == channel_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def list_guild_ticket_lobbies(self, guild_id: int) -> list[tuple[TicketChannelLobby, list[int]]]:
        """後台用：該伺服器還沒移除的大廳與各自的管理身分組 ID（依 role_id）；順序為大廳頻道 ID 由小到大。"""
        lobbies = self.session.exec(
            select(TicketChannelLobby)
            .where(TicketChannelLobby.guild_id == guild_id, TicketChannelLobby.removed_at.is_(None))
            .order_by(TicketChannelLobby.channel_id)
            .execution_options(populate_existing=True)
        ).all()
        if not lobbies:
            return []
        roles = self.session.exec(
            select(TicketLobbyManagerRole)
            .where(TicketLobbyManagerRole.lobby_channel_id.in_([lobby.channel_id for lobby in lobbies]))
            .order_by(TicketLobbyManagerRole.role_id)
        ).all()
        by_lobby: dict[int, list[int]] = {}
        for r in roles:
            by_lobby.setdefault(r.lobby_channel_id, []).append(r.role_id)
        return [(lobby, by_lobby.get(lobby.channel_id, [])) for lobby in lobbies]

    def list_guild_ticket_channels(self, guild_id: int) -> list[TicketChannel]:
        """後台用：該伺服器所有還有紀錄的私人頻道（含已鎖定），依建立時間由舊到新。"""
        stmt = (
            select(TicketChannel)
            .where(TicketChannel.guild_id == guild_id)
            .order_by(TicketChannel.created_at, TicketChannel.channel_id)
            .execution_options(populate_existing=True)
        )
        return list(self.session.exec(stmt).all())

    def delete_ticket_channels(self, channel_ids: list[int]) -> None:
        """移除私人頻道的紀錄（頻道已在 Discord 被刪除時用）。"""
        if not channel_ids:
            return
        self.session.exec(delete(TicketChannel).where(TicketChannel.channel_id.in_(channel_ids)))
        self.session.commit()

    def list_unassigned_ticket_channels(self) -> list[TicketChannel]:
        """回填腳本用：還沒歸屬大廳的私人頻道。"""
        return list(self.session.exec(select(TicketChannel).where(TicketChannel.lobby_channel_id.is_(None))).all())

    def list_all_active_ticket_lobbies(self) -> list[TicketChannelLobby]:
        """回填腳本用：所有伺服器還沒移除的大廳。"""
        return list(self.session.exec(select(TicketChannelLobby).where(TicketChannelLobby.removed_at.is_(None))).all())

    def set_ticket_channel_lobby(self, channel_id: int, lobby_channel_id: int) -> None:
        """回填腳本用：寫入私人頻道所屬的大廳。"""
        self.session.exec(
            update(TicketChannel)
            .where(TicketChannel.channel_id == channel_id)
            .values(lobby_channel_id=lobby_channel_id)
        )
        self.session.commit()

    # ====== 後台：大廳寫入（P-02） ======
    def get_ticket_lobby_snapshot(self, channel_id: int) -> dict | None:
        """大廳目前的設定（含已移除的），不綁 session；不存在回 None。`manager_role_ids` 依 role_id 排序。"""
        lobby = self.session.exec(
            select(TicketChannelLobby)
            .where(TicketChannelLobby.channel_id == channel_id)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if lobby is None:
            return None
        roles = self.session.exec(
            select(TicketLobbyManagerRole.role_id)
            .where(TicketLobbyManagerRole.lobby_channel_id == channel_id)
            .order_by(TicketLobbyManagerRole.role_id)
        ).all()
        return {
            "channel_id": lobby.channel_id,
            "guild_id": lobby.guild_id,
            "message_id": lobby.message_id,
            "category_id": lobby.category_id,
            "ticket_category_id": lobby.ticket_category_id,
            "name_prefix": lobby.name_prefix,
            "one_per_user": lobby.one_per_user,
            "max_open": lobby.max_open,
            "next_number": lobby.next_number,
            "content_json": lobby.content_json,
            "button_label": lobby.button_label,
            "button_emoji": lobby.button_emoji,
            "removed_at": lobby.removed_at,
            "manager_role_ids": list(roles),
        }

    def _replace_lobby_manager_roles(self, lobby_channel_id: int, role_ids: list[int]) -> None:
        self.session.exec(
            delete(TicketLobbyManagerRole).where(TicketLobbyManagerRole.lobby_channel_id == lobby_channel_id)
        )
        for role_id in sorted(set(role_ids)):
            self.session.add(TicketLobbyManagerRole(lobby_channel_id=lobby_channel_id, role_id=role_id))

    def insert_ticket_lobby(self, values: dict, manager_role_ids: list[int]) -> bool:
        """新增大廳與管理身分組。`values` 含 `channel_id`、`guild_id`、`message_id`、`category_id` 與各設定欄位，不含 `next_number`。

        同頻道有已移除的列時覆寫它並清掉 `removed_at`，保留 `next_number`（流水號不回收）；已有還在使用的大廳回 False，什麼都不寫。
        """
        try:
            row = self.session.get(TicketChannelLobby, values["channel_id"], populate_existing=True)
            if row is not None and row.removed_at is None:
                self.session.rollback()
                return False
            if row is None:
                self.session.add(TicketChannelLobby(**values))
            else:
                for key, value in values.items():
                    setattr(row, key, value)
                row.removed_at = None
            self._replace_lobby_manager_roles(values["channel_id"], manager_role_ids)
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            return False
        return True

    def update_ticket_lobby_if(
        self, channel_id: int, original: dict, values: dict, manager_role_ids: list[int] | None = None
    ) -> bool:
        """大廳目前的欄位都等於 `original` 才更新（一個 UPDATE 判斷，不會覆蓋同時的修改）；`manager_role_ids` 不為 None 時同一交易換掉管理身分組。

        已移除、不存在或有欄位不同回 False，什麼都不寫。
        """
        conditions = [TicketChannelLobby.channel_id == channel_id, TicketChannelLobby.removed_at.is_(None)]
        for key, value in original.items():
            column = getattr(TicketChannelLobby, key)
            conditions.append(column.is_(None) if value is None else column == value)
        result = self.session.exec(update(TicketChannelLobby).where(*conditions).values(**values))
        if result.rowcount != 1:
            self.session.rollback()
            return False
        if manager_role_ids is not None:
            self._replace_lobby_manager_roles(channel_id, manager_role_ids)
        self.session.commit()
        return True

    def set_lobby_manager_roles(self, channel_id: int, role_ids: list[int]) -> None:
        self._replace_lobby_manager_roles(channel_id, role_ids)
        self.session.commit()

    def remove_ticket_lobby(self, channel_id: int) -> bool:
        """移除大廳：標記已移除，底下的私人頻道改為未歸屬，同一個交易。原本就不在使用中回 False，什麼都不寫。"""
        result = self.session.exec(
            update(TicketChannelLobby)
            .where(TicketChannelLobby.channel_id == channel_id, TicketChannelLobby.removed_at.is_(None))
            .values(removed_at=nowtz())
        )
        if result.rowcount != 1:
            self.session.rollback()
            return False
        self.session.exec(
            update(TicketChannel).where(TicketChannel.lobby_channel_id == channel_id).values(lobby_channel_id=None)
        )
        self.session.commit()
        return True

    def move_ticket_lobby(
        self, old_channel_id: int, new_channel_id: int, values: dict, manager_role_ids: list[int]
    ) -> bool:
        """大廳換到另一個頻道（原頻道被刪除時重新選頻道）：同一交易搬主鍵、管理身分組與底下私人頻道的歸屬，保留 `next_number`。

        `values` 是要寫入的欄位（不含 `channel_id`、`guild_id`、`next_number`）。新頻道已有還在使用的大廳、或原大廳不在使用中回 False；
        新頻道上有已移除的舊列則刪掉它。
        """
        old = self.session.exec(
            select(TicketChannelLobby).where(TicketChannelLobby.channel_id == old_channel_id)
        ).one_or_none()
        if old is None or old.removed_at is not None:
            self.session.rollback()
            return False
        target = self.session.exec(
            select(TicketChannelLobby).where(TicketChannelLobby.channel_id == new_channel_id)
        ).one_or_none()
        if target is not None and target.removed_at is None:
            self.session.rollback()
            return False
        try:
            if target is not None:
                self.session.exec(delete(TicketChannelLobby).where(TicketChannelLobby.channel_id == new_channel_id))
            self.session.exec(
                update(TicketChannelLobby)
                .where(TicketChannelLobby.channel_id == old_channel_id)
                .values(channel_id=new_channel_id, **values)
            )
            self.session.exec(
                delete(TicketLobbyManagerRole).where(
                    TicketLobbyManagerRole.lobby_channel_id.in_([old_channel_id, new_channel_id])
                )
            )
            for role_id in sorted(set(manager_role_ids)):
                self.session.add(TicketLobbyManagerRole(lobby_channel_id=new_channel_id, role_id=role_id))
            self.session.exec(
                update(TicketChannel)
                .where(TicketChannel.lobby_channel_id == old_channel_id)
                .values(lobby_channel_id=new_channel_id)
            )
            self.session.commit()
        except IntegrityError:
            self.session.rollback()
            return False
        return True

    def list_lobby_ticket_channels(self, lobby_channel_id: int) -> list[TicketChannel]:
        """大廳底下還有紀錄的私人頻道（含已鎖定）。"""
        stmt = (
            select(TicketChannel)
            .where(TicketChannel.lobby_channel_id == lobby_channel_id)
            .order_by(TicketChannel.channel_id)
            .execution_options(populate_existing=True)
        )
        return list(self.session.exec(stmt).all())

    def set_ticket_locked_overwrites(self, updates: dict[int, str]) -> None:
        """寫入私人頻道鎖定前的覆寫（JSON）。"""
        for channel_id, value in updates.items():
            self.session.exec(
                update(TicketChannel).where(TicketChannel.channel_id == channel_id).values(locked_overwrites_json=value)
            )
        self.session.commit()

    # ====== 開單（P-03） ======
    def count_open_lobby_tickets(self, lobby_id: int) -> int:
        """大廳底下還沒刪除的私人頻道數，含已鎖定（開單上限以此判斷）。"""
        stmt = select(func.count()).select_from(TicketChannel).where(TicketChannel.lobby_channel_id == lobby_id)
        return self.session.exec(stmt).one()

    def find_user_ticket(self, lobby_id: int, user_id: int) -> int | None:
        """使用者在該大廳還沒刪除的私人頻道（含已鎖定）的頻道 ID，沒有回 None；有多張時回最早建立的。"""
        stmt = (
            select(TicketChannel.channel_id)
            .where(TicketChannel.lobby_channel_id == lobby_id, TicketChannel.creator_id == user_id)
            .order_by(TicketChannel.created_at, TicketChannel.channel_id)
            .limit(1)
        )
        return self.session.exec(stmt).first()

    def take_ticket_number(self, lobby_id: int) -> int | None:
        """取得大廳的下一個流水號並遞增（單一 UPDATE ... RETURNING，號碼不回收）；大廳不存在或已移除回 None。"""
        stmt = (
            update(TicketChannelLobby)
            .where(TicketChannelLobby.channel_id == lobby_id, TicketChannelLobby.removed_at.is_(None))
            .values(next_number=TicketChannelLobby.next_number + 1)
            .returning(TicketChannelLobby.next_number)
        )
        taken = self.session.exec(stmt).scalar_one_or_none()
        self.session.commit()
        return None if taken is None else taken - 1

    # ====== 鎖定、重開與刪除（P-04） ======
    def get_ticket_snapshot(self, channel_id: int) -> dict | None:
        """私人頻道目前的紀錄，不綁 session；不存在回 None。"""
        t = self.session.exec(
            select(TicketChannel)
            .where(TicketChannel.channel_id == channel_id)
            .execution_options(populate_existing=True)
        ).one_or_none()
        if t is None:
            return None
        return {
            "channel_id": t.channel_id,
            "guild_id": t.guild_id,
            "creator_id": t.creator_id,
            "closed_at": t.closed_at,
            "closer_id": t.closer_id,
            "view_message_id": t.view_message_id,
            "lobby_channel_id": t.lobby_channel_id,
            "locked_overwrites_json": t.locked_overwrites_json,
        }

    def lock_ticket_record(
        self, channel_id: int, closer_id: int, closed_at: datetime, locked_overwrites_json: str
    ) -> bool:
        """記錄鎖定（鎖定者、時間、鎖定前的覆寫）；紀錄不存在或已鎖定回 False，什麼都不寫。"""
        result = self.session.exec(
            update(TicketChannel)
            .where(TicketChannel.channel_id == channel_id, TicketChannel.closed_at.is_(None))
            .values(closed_at=closed_at, closer_id=closer_id, locked_overwrites_json=locked_overwrites_json)
        )
        ok = result.rowcount == 1
        self.session.commit()
        return ok

    def reopen_ticket_record(self, channel_id: int) -> bool:
        """記錄重開：清掉鎖定者、時間與保存的覆寫；紀錄不存在或未鎖定回 False，什麼都不寫。"""
        result = self.session.exec(
            update(TicketChannel)
            .where(TicketChannel.channel_id == channel_id, TicketChannel.closed_at.is_not(None))
            .values(closed_at=None, closer_id=None, locked_overwrites_json=None)
        )
        ok = result.rowcount == 1
        self.session.commit()
        return ok

    def list_all_ticket_channels(self) -> list[TicketChannel]:
        """bot 啟動載入私人頻道按鈕用：所有伺服器還有紀錄的私人頻道（含已鎖定）。"""
        return list(self.session.exec(select(TicketChannel).order_by(TicketChannel.channel_id)).all())


class RoleSaveRepository(BaseRepository):
    def list_cup_managed_roles(self, guild_id: int) -> set[int]:
        return set(self.session.exec(select(CupManagedRole.role_id).where(CupManagedRole.guild_id == guild_id)))

    def replace_cup_managed_roles(self, guild_id: int, role_ids: set[int]) -> None:
        self.session.exec(delete(CupManagedRole).where(CupManagedRole.guild_id == guild_id))
        self.session.add_all(CupManagedRole(guild_id=guild_id, role_id=role_id) for role_id in role_ids)
        self.session.commit()

    # * role_save
    def get_role_save(self, discord_id: int):
        stmt = (
            select(RoleSave)
            .join(RoleSaveMember, RoleSaveMember.role_id == RoleSave.role_id)
            .where(RoleSaveMember.discord_id == discord_id)
            .order_by(RoleSave.created_at, desc(RoleSaveMember.role_id))
        )
        result = self.session.exec(stmt).all()
        return result

    def get_role_save_count(self, discord_id: int):
        stmt = select(func.count()).select_from(RoleSaveMember).where(RoleSaveMember.discord_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_role_save_count_list(self):
        stmt = (
            select(RoleSaveMember.discord_id, func.count())
            .select_from(RoleSaveMember)
            .join(RoleSave, RoleSaveMember.role_id == RoleSave.role_id)
            .group_by(RoleSaveMember.discord_id)
            .order_by(desc(func.count()))
        )
        result = self.session.exec(stmt).all()
        return {i[0]: i[1] for i in result}

    def add_role_save(self, role: discord.Role):
        role_save = RoleSave(role_id=role.id, role_name=role.name, created_at=role.created_at)
        self.session.merge(role_save)
        for member in role.members:
            self.session.merge(RoleSaveMember(discord_id=member.id, role_id=role.id))
        self.commit()

    # * ReactionRole
    def get_reaction_roles_all(self) -> dict[int, list[ReactionRoleOption]]:
        stmt = select(ReactionRoleOption)
        result = self.session.exec(stmt).all()
        dct = dict()
        for i in result:
            if i.message_id not in dct:
                dct[i.message_id] = list()
            dct[i.message_id].append(i)
        return dct

    def get_reaction_roles_by_message(self, message_id: int):
        stmt = (
            select(ReactionRoleOption)
            .where(ReactionRoleOption.message_id == message_id)
            .order_by(ReactionRoleOption.position, ReactionRoleOption.role_id)
        )
        result = self.session.exec(stmt).all()
        return result

    def list_guild_reaction_roles(self, guild_id: int) -> list[tuple[ReactionRoleMessage, list[ReactionRoleOption]]]:
        """這個伺服器所有反應身分組訊息與其按鈕（按鈕依 position 排序）；順序為訊息 ID 由小到大。"""
        messages = self.session.exec(
            select(ReactionRoleMessage)
            .where(ReactionRoleMessage.guild_id == guild_id)
            .order_by(ReactionRoleMessage.message_id)
        ).all()
        if not messages:
            return []
        options = self.session.exec(
            select(ReactionRoleOption)
            .where(ReactionRoleOption.message_id.in_([m.message_id for m in messages]))
            .order_by(ReactionRoleOption.position, ReactionRoleOption.role_id)
        ).all()
        by_message: dict[int, list[ReactionRoleOption]] = {}
        for o in options:
            by_message.setdefault(o.message_id, []).append(o)
        return [(m, by_message.get(m.message_id, [])) for m in messages]

    def get_reaction_role_snapshot(self, message_id: int) -> dict | None:
        """一則反應身分組訊息目前的狀態，供編輯時比對衝突；不存在回 None。按鈕依 position 排序。"""
        message = self.get_reaction_role_message(message_id)
        if message is None:
            return None
        return {
            "guild_id": message.guild_id,
            "channel_id": message.channel_id,
            "content_json": message.content_json,
            "buttons": [
                {"role_id": o.role_id, "title": o.title, "emoji": o.emoji, "style": o.style}
                for o in self.get_reaction_roles_by_message(message_id)
            ],
        }

    def replace_reaction_role_message(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
        content_json: str | None,
        options: list[ReactionRoleOption],
    ) -> None:
        """同一個交易內寫入訊息紀錄並以 options 取代全部按鈕；position 依 options 的順序重編。

        紀錄不存在就新增；content_json 為 None 時保留原本存的內容。
        """
        existing = self.session.get(ReactionRoleMessage, (guild_id, channel_id, message_id))
        if existing is None:
            self.session.add(
                ReactionRoleMessage(
                    guild_id=guild_id, channel_id=channel_id, message_id=message_id, content_json=content_json
                )
            )
        elif content_json is not None:
            existing.content_json = content_json
        self.session.exec(delete(ReactionRoleOption).where(ReactionRoleOption.message_id == message_id))
        for position, option in enumerate(options):
            option.position = position
            self.session.add(option)
        self.commit()

    def move_reaction_role_message(
        self,
        old_id: int,
        new_channel_id: int,
        new_id: int,
        content_json: str | None = None,
        keep_role_ids: list[int] | None = None,
    ) -> bool:
        """重新發送後，同一個交易內把訊息紀錄與按鈕換成新訊息。

        keep_role_ids 不為 None 時，只保留這些身分組的按鈕（略過的失效按鈕刪除），position 依清單順序重編；
        content_json 為 None 時保留原本存的內容。紀錄不存在時什麼都不做；回傳是否有移動。
        """
        row = self.session.exec(
            select(ReactionRoleMessage).where(ReactionRoleMessage.message_id == old_id)
        ).one_or_none()
        if row is None:
            return False
        content = content_json if content_json is not None else row.content_json
        self.session.exec(
            update(ReactionRoleMessage)
            .where(ReactionRoleMessage.message_id == old_id)
            .values(channel_id=new_channel_id, message_id=new_id, content_json=content)
        )
        if keep_role_ids is not None:
            self.session.exec(
                delete(ReactionRoleOption).where(
                    ReactionRoleOption.message_id == old_id, ReactionRoleOption.role_id.not_in(keep_role_ids)
                )
            )
            for position, role_id in enumerate(keep_role_ids):
                self.session.exec(
                    update(ReactionRoleOption)
                    .where(ReactionRoleOption.message_id == old_id, ReactionRoleOption.role_id == role_id)
                    .values(position=position)
                )
        self.session.exec(
            update(ReactionRoleOption).where(ReactionRoleOption.message_id == old_id).values(message_id=new_id)
        )
        self.commit()
        return True

    def set_reaction_role_content(self, message_id: int, content_json: str) -> bool:
        """只在 content_json 為 null 時寫入（上線回填用）；回傳是否有寫入。"""
        result = self.session.exec(
            update(ReactionRoleMessage)
            .where(ReactionRoleMessage.message_id == message_id, ReactionRoleMessage.content_json.is_(None))
            .values(content_json=content_json)
        )
        self.commit()
        return result.rowcount > 0

    def get_reaction_role_message_all(self):
        stmt = select(ReactionRoleMessage)
        result = self.session.exec(stmt).all()
        return result

    def get_reaction_role_message(self, message_id: int):
        stmt = select(ReactionRoleMessage).where(ReactionRoleMessage.message_id == message_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def delete_reaction_role_message(self, message_id: int):
        stmt = delete(ReactionRoleMessage).where(ReactionRoleMessage.message_id == message_id)
        self.session.exec(stmt)

        stmt = delete(ReactionRoleOption).where(ReactionRoleOption.message_id == message_id)
        self.session.exec(stmt)
        self.session.commit()

    def delete_reaction_role(self, message_id: int, role_id: int):
        stmt = delete(ReactionRoleOption).where(
            ReactionRoleOption.message_id == message_id, ReactionRoleOption.role_id == role_id
        )
        self.session.exec(stmt)
        self.session.commit()


class WarningRepository(BaseRepository):
    # * warning
    def add_warning(
        self,
        discord_id: int,
        moderate_type: WarningType,
        moderate_user: int,
        create_guild: int,
        create_time: datetime,
        reason: str = None,
        last_time: timedelta = None,
        guild_only=True,
    ) -> int:
        """給予用戶警告\n
        returns: 新增的warning_id
        """
        warning = UserModerate(
            discord_id=discord_id,
            moderate_type=moderate_type,
            moderate_user=moderate_user,
            create_guild=create_guild,
            create_time=create_time,
            reason=reason,
            last_time=last_time,
            guild_only=guild_only,
            officially_given=create_guild in get_settings().DEBUG_GUILDS,
        )
        self.session.add(warning)
        self.session.commit()
        return warning.warning_id

    def get_warning(self, warning_id: int):
        """取得警告單"""
        stmt = select(UserModerate).where(UserModerate.warning_id == warning_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_warnings(self, discord_id: int, guild_id: int = None):
        """取得用戶的警告列表
        :param guild_id: 若給予，則額外查詢該伺服器內的紀錄
        """
        if guild_id:
            stmt = select(UserModerate).where(
                UserModerate.discord_id == discord_id,
                or_(not_(UserModerate.guild_only), UserModerate.create_guild == guild_id),
            )
        else:
            stmt = select(UserModerate).where(UserModerate.discord_id == discord_id, not_(UserModerate.guild_only))
        result = self.session.exec(stmt).all()
        return WarningList(result, discord_id)

    def list_guild_warnings(
        self, guild_id: int, member_id: int | None, kind: WarningType | None, offset: int, limit: int
    ) -> tuple[list[UserModerate], int]:
        """後台用：該伺服器發出的紀錄（不論是否跨群），依 create_time 由新到舊；回傳 (該頁紀錄, 符合條件的總數)。"""
        conditions = [UserModerate.create_guild == guild_id]
        if member_id is not None:
            conditions.append(UserModerate.discord_id == member_id)
        if kind is not None:
            conditions.append(UserModerate.moderate_type == kind)
        total = self.session.exec(select(func.count()).select_from(UserModerate).where(*conditions)).one()
        stmt = (
            select(UserModerate)
            .where(*conditions)
            .order_by(UserModerate.create_time.desc(), UserModerate.warning_id.desc())
            .offset(offset)
            .limit(limit)
        )
        return list(self.session.exec(stmt.execution_options(populate_existing=True)).all()), total

    def list_user_warnings(self, discord_id: int, offset: int, limit: int) -> tuple[list[UserModerate], int]:
        """個人區用：該 Discord 收到的所有紀錄，依 create_time 由新到舊；回傳 (該頁紀錄, 總數)。"""
        total = self.session.exec(
            select(func.count()).select_from(UserModerate).where(UserModerate.discord_id == discord_id)
        ).one()
        stmt = (
            select(UserModerate)
            .where(UserModerate.discord_id == discord_id)
            .order_by(UserModerate.create_time.desc(), UserModerate.warning_id.desc())
            .offset(offset)
            .limit(limit)
        )
        return list(self.session.exec(stmt.execution_options(populate_existing=True)).all()), total

    def get_warnings_count(self, discord_id: int, guild_id: int = None):
        if guild_id:
            stmt = select(func.count()).where(
                UserModerate.discord_id == discord_id, UserModerate.create_guild == guild_id
            )
        else:
            stmt = select(func.count()).where(UserModerate.discord_id == discord_id, not_(UserModerate.guild_only))
        result = self.session.exec(stmt).one()
        return result

    def remove_warning(self, warning_id: int):
        """移除用戶警告"""
        stmt = delete(UserModerate).where(UserModerate.warning_id == warning_id)
        self.session.exec(stmt)
        self.session.commit()

    def get_warning_count(self, discord_id: int, guild_id: int) -> int:
        """查詢自上次禁言後的警告次數：本伺服器發出的警告，且晚於該成員在本伺服器的最後一筆禁言紀錄。

        先後順序用自增的 warning_id 判斷，create_time 只到秒，同一秒內的紀錄分不出先後。
        """
        last_timeout_id = self.session.exec(
            select(func.max(UserModerate.warning_id)).where(
                UserModerate.discord_id == discord_id,
                UserModerate.create_guild == guild_id,
                UserModerate.moderate_type == WarningType.Timeout,
            )
        ).one()

        stmt = select(func.count()).where(
            UserModerate.discord_id == discord_id,
            UserModerate.create_guild == guild_id,
            UserModerate.moderate_type == WarningType.Warning,
            UserModerate.warning_id > (last_timeout_id or 0),
        )
        return self.session.exec(stmt).one()


class PollRepository(BaseRepository):
    # * poll
    def get_poll(self, poll_id: int):
        stmt = select(Poll).where(Poll.poll_id == poll_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def delete_poll(self, poll_id: int):
        """刪除投票與它的選項、身分組設定、成員的票（同一個 transaction）；投票不存在時什麼都不做。"""
        self.session.exec(delete(UserPoll).where(UserPoll.poll_id == poll_id))
        self.session.exec(delete(PollOption).where(PollOption.poll_id == poll_id))
        self.session.exec(delete(PollRole).where(PollRole.poll_id == poll_id))
        self.session.exec(delete(Poll).where(Poll.poll_id == poll_id))
        self.session.commit()

    def get_poll_fresh(self, poll_id: int):
        """讀出投票目前的值（populate_existing）；長駐的 PollView 與排程 job 持有的 instance 可能已過期，結算前用它重讀。"""
        stmt = select(Poll).where(Poll.poll_id == poll_id).execution_options(populate_existing=True)
        return self.session.exec(stmt).one_or_none()

    def poll_vote_rows(self, poll_id: int, include_alt: bool) -> list[tuple[int, int, int, datetime]]:
        """逐票：(成員 ID, 選項 ID, 權重, 投票時間)，依投票時間排序；include_alt 為 False 時排除小帳。"""
        votes = self.get_users_poll(poll_id, include_alt)
        return [
            (v.discord_id, v.vote_option, v.vote_magnification or 1, v.vote_at)
            for v in sorted(votes, key=lambda v: (v.vote_at, v.discord_id, v.vote_option))
        ]

    def count_poll_voters(self, polls: list[Poll]) -> dict[int, int]:
        """後台用：各投票不重複的成員數，依各投票自己的 ban_alternate_account_voting 排除小帳；沒人投票的不在結果裡。"""
        result: dict[int, int] = {}
        for ban_alt in (False, True):
            ids = [p.poll_id for p in polls if bool(p.ban_alternate_account_voting) == ban_alt]
            if not ids:
                continue
            stmt = select(UserPoll.poll_id, func.count(func.distinct(UserPoll.discord_id))).select_from(UserPoll)
            if ban_alt:
                stmt = stmt.join(UserAccount, UserPoll.discord_id == UserAccount.alternate_account, isouter=True).where(
                    UserAccount.alternate_account.is_(None)
                )
            stmt = stmt.where(UserPoll.poll_id.in_(ids)).group_by(UserPoll.poll_id)
            result.update({poll_id: count for poll_id, count in self.session.exec(stmt).all()})
        return result

    def list_active_guild_polls(self, guild_id: int):
        """後台用：該伺服器進行中的投票，依建立時間由新到舊。"""
        stmt = (
            select(Poll)
            .where(Poll.guild_id == guild_id, Poll.end_at.is_(None))
            .order_by(Poll.created_at.desc(), Poll.poll_id.desc())
            .execution_options(populate_existing=True)
        )
        return list(self.session.exec(stmt).all())

    def list_guild_polls(self, guild_id: int, since: datetime | None, offset: int, limit: int):
        """後台用：該伺服器已結算的投票，依結算時間由新到舊；since 不為 None 時只列這個時間之後建立的。"""
        stmt = select(Poll).where(Poll.guild_id == guild_id, Poll.end_at.is_not(None))
        if since is not None:
            stmt = stmt.where(Poll.created_at >= since)
        stmt = stmt.order_by(Poll.end_at.desc(), Poll.poll_id.desc()).offset(offset).limit(limit)
        return list(self.session.exec(stmt.execution_options(populate_existing=True)).all())

    def get_active_polls(self):
        stmt = select(Poll).where(Poll.end_at.is_(None))
        result = self.session.exec(stmt).all()
        return result

    def get_poll_options(self, poll_id: int):
        stmt = select(PollOption).where(PollOption.poll_id == poll_id)
        result = self.session.exec(stmt).all()
        return result

    def add_poll_option(self, poll_id: int, options: list):
        lst = list()
        count = 0
        for option in options:
            count += 1
            lst.append(PollOption(poll_id=poll_id, option_id=count, option_name=option))

        self.session.add_all(lst)
        self.session.commit()

    def set_user_poll(
        self,
        poll_id: int,
        discord_id: int,
        vote_option: int = None,
        vote_at: datetime = None,
        vote_magnification: int = 1,
        max_can_vote: int = None,
    ):
        """
        Sets the user's poll vote in the database.

        Args:
            poll_id (int): The ID of the poll.
            discord_id (int): The ID of the user on Discord.
            vote_option (int, optional): The option the user voted for. Defaults to None.
            vote_at (datetime, optional): The timestamp of the vote. Defaults to None.
            vote_magnification (int, optional): The magnification of the vote. Defaults to 1.
            max_can_vote (int, optional): The maximum number of votes the user can cast. Defaults to None.

        Returns:
            int: The result of the operation.
                -1 if the user's vote was deleted,\n
                1 if the user's vote was inserted or updated, \n
                2 if the user's vote reach the max poll can vote.

        Raises:
            SQLNotFoundError: If the poll with the given ID is not found in the database.
        """
        count = 0
        if max_can_vote:
            count = self.get_user_vote_count(poll_id, discord_id)
            if count > max_can_vote:
                return 2

        vote = UserPoll(
            poll_id=poll_id,
            discord_id=discord_id,
            vote_option=vote_option,
            vote_at=vote_at,
            vote_magnification=vote_magnification,
        )
        stmt = select(UserPoll).where(
            UserPoll.poll_id == poll_id, UserPoll.discord_id == discord_id, UserPoll.vote_option == vote_option
        )
        result = self.session.exec(stmt).one_or_none()
        if result:
            self.session.delete(result)
            text = -1

        elif count == max_can_vote:
            return 2

        else:
            self.session.add(vote)
            text = 1

        self.session.commit()
        return text

    def get_user_vote_count(self, poll_id, discord_id):
        stmt = select(func.count()).where(UserPoll.poll_id == poll_id, UserPoll.discord_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result or 0

    def add_user_poll(
        self, poll_id: int, discord_id: int, vote_option: int, vote_at: datetime, vote_magnification: int = 1
    ):
        self.session.merge(
            UserPoll(
                poll_id=poll_id,
                discord_id=discord_id,
                vote_option=vote_option,
                vote_at=vote_at,
                vote_magnification=vote_magnification,
            )
        )
        self.session.commit()

    def remove_user_poll(self, poll_id: int, discord_id: int):
        stmt = delete(UserPoll).where(UserPoll.poll_id == poll_id, UserPoll.discord_id == discord_id)
        self.session.exec(stmt)
        self.session.commit()

    def get_user_poll(self, poll_id: int, discord_id: int):
        stmt = (
            select(UserPoll, PollOption.option_name)
            .select_from(UserPoll)
            .join(
                PollOption,
                and_(UserPoll.vote_option == PollOption.option_id, UserPoll.poll_id == PollOption.poll_id),
                isouter=True,
            )
            .where(UserPoll.poll_id == poll_id, UserPoll.discord_id == discord_id)
        )
        result = self.session.exec(stmt).all()
        return result

    def get_users_poll(self, poll_id: int, include_alternatives_accounts=True):
        if include_alternatives_accounts:
            stmt = select(UserPoll).where(UserPoll.poll_id == poll_id)
        else:
            stmt = (
                select(UserPoll)
                .select_from(UserPoll)
                .join(UserAccount, UserPoll.discord_id == UserAccount.alternate_account, isouter=True)
                .where(UserPoll.poll_id == poll_id, UserAccount.alternate_account.is_(None))
            )
        result = self.session.exec(stmt).all()
        return result

    def get_poll_vote_count(self, poll_id: int, include_alternatives_accounts=True):
        if include_alternatives_accounts:
            stmt = (
                select(UserPoll.vote_option, func.sum(UserPoll.vote_magnification))
                .where(UserPoll.poll_id == poll_id)
                .group_by(UserPoll.vote_option)
            )
        else:
            stmt = (
                select(UserPoll.vote_option, func.sum(UserPoll.vote_magnification))
                .select_from(UserPoll)
                .join(UserAccount, UserPoll.discord_id == UserAccount.alternate_account, isouter=True)
                .where(UserPoll.poll_id == poll_id, UserAccount.alternate_account.is_(None))
                .group_by(UserPoll.vote_option)
            )
        result = self.session.exec(stmt).all()
        return {str(i[0]): i[1] for i in result}

    def get_poll_role(self, poll_id: int, is_only_role: bool | None = None):
        if is_only_role is not None:
            stmt = select(PollRole).where(PollRole.poll_id == poll_id, PollRole.is_only_role == is_only_role)
        else:
            stmt = select(PollRole).where(PollRole.poll_id == poll_id)
        result = self.session.exec(stmt).all()
        return result

    def list_user_polls(
        self, discord_id: int, offset: int, limit: int
    ) -> tuple[list[tuple[Poll | None, int, datetime, list[str]]], int]:
        """個人區用：該 Discord 參與過的投票，以投票為單位（複選合併成一筆）依最早投票時間由新到舊分頁。

        回傳 (該頁 [(投票（已刪除時為 None）, poll_id, 最早一筆的 vote_at, 選項文字依 option_id 排序]，投票總數)。
        """
        mine = UserPoll.discord_id == discord_id
        total = self.session.exec(select(func.count(func.distinct(UserPoll.poll_id))).where(mine)).one()
        first_at = func.min(UserPoll.vote_at)
        page = self.session.exec(
            select(UserPoll.poll_id, first_at)
            .where(mine)
            .group_by(UserPoll.poll_id)
            .order_by(first_at.desc(), UserPoll.poll_id.desc())
            .offset(offset)
            .limit(limit)
        ).all()
        if not page:
            return [], total
        ids = [poll_id for poll_id, _ in page]
        polls = {
            p.poll_id: p
            for p in self.session.exec(
                select(Poll).where(Poll.poll_id.in_(ids)).execution_options(populate_existing=True)
            ).all()
        }
        options: dict[int, list[tuple[int, str]]] = {}
        rows = self.session.exec(
            select(UserPoll.poll_id, UserPoll.vote_option, PollOption.option_name)
            .select_from(UserPoll)
            .join(
                PollOption,
                and_(UserPoll.vote_option == PollOption.option_id, UserPoll.poll_id == PollOption.poll_id),
                isouter=True,
            )
            .where(mine, UserPoll.poll_id.in_(ids))
            .order_by(UserPoll.vote_option)
        ).all()
        for poll_id, option_id, name in rows:
            options.setdefault(poll_id, []).append((option_id, name if name is not None else str(option_id)))
        return [
            (polls.get(poll_id), poll_id, at, [n for _, n in options.get(poll_id, [])]) for poll_id, at in page
        ], total

    # * Giveaway
    def list_user_giveaways(
        self, discord_id: int, offset: int, limit: int
    ) -> tuple[list[tuple[GiveawayUser, Giveaway | None]], int]:
        """個人區用：該 Discord 參加過的抽獎，依參加時間由新到舊；回傳 (該頁 (參加紀錄, 抽獎，已刪除時為 None)，總數)。"""
        total = self.session.exec(
            select(func.count()).select_from(GiveawayUser).where(GiveawayUser.user_id == discord_id)
        ).one()
        stmt = (
            select(GiveawayUser, Giveaway)
            .select_from(GiveawayUser)
            .join(Giveaway, GiveawayUser.giveaway_id == Giveaway.id, isouter=True)
            .where(GiveawayUser.user_id == discord_id)
            .order_by(GiveawayUser.join_at.desc(), GiveawayUser.giveaway_id.desc())
            .offset(offset)
            .limit(limit)
        )
        return [(u, g) for u, g in self.session.exec(stmt.execution_options(populate_existing=True)).all()], total

    def get_user_in_giveaway(self, giveaway_id: int, discord_id: int):
        stmt = select(GiveawayUser).where(GiveawayUser.giveaway_id == giveaway_id, GiveawayUser.user_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_giveaway_users(self, giveaway_id: int):
        stmt = select(GiveawayUser).where(GiveawayUser.giveaway_id == giveaway_id)
        result = self.session.exec(stmt).all()
        return result

    def get_giveaway(self, giveaway_id: int):
        stmt = select(Giveaway).where(Giveaway.id == giveaway_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_giveaway_fresh(self, giveaway_id: int):
        """讀出抽獎目前的值（populate_existing）；長駐的 GiveawayView 與排程 job 持有的 instance 可能已過期，開獎或重抽前用它重讀。"""
        stmt = select(Giveaway).where(Giveaway.id == giveaway_id).execution_options(populate_existing=True)
        return self.session.exec(stmt).one_or_none()

    def list_active_guild_giveaways(self, guild_id: int):
        """後台用：該伺服器進行中的抽獎，依預計開獎時間（結束時間，未設定排最後）由近到遠。"""
        stmt = (
            select(Giveaway)
            .where(Giveaway.guild_id == guild_id, Giveaway.is_on)
            .order_by(Giveaway.end_at.asc().nulls_last(), Giveaway.id.asc())
            .execution_options(populate_existing=True)
        )
        return list(self.session.exec(stmt).all())

    def list_guild_giveaways(self, guild_id: int, since: datetime | None, offset: int, limit: int):
        """後台用：該伺服器已結束的抽獎，依結束時間由新到舊；since 不為 None 時只列這個時間之後建立的。"""
        stmt = select(Giveaway).where(Giveaway.guild_id == guild_id, not_(Giveaway.is_on))
        if since is not None:
            stmt = stmt.where(Giveaway.created_at >= since)
        stmt = stmt.order_by(Giveaway.end_at.desc().nulls_last(), Giveaway.id.desc()).offset(offset).limit(limit)
        return list(self.session.exec(stmt.execution_options(populate_existing=True)).all())

    def count_giveaway_users(self, giveaway_ids: list[int]) -> dict[int, int]:
        """後台用：各抽獎的參加人數，沒有人參加的抽獎不在結果裡。"""
        if not giveaway_ids:
            return {}
        stmt = (
            select(GiveawayUser.giveaway_id, func.count())
            .where(GiveawayUser.giveaway_id.in_(giveaway_ids))
            .group_by(GiveawayUser.giveaway_id)
        )
        return {gid: count for gid, count in self.session.exec(stmt).all()}

    def get_active_giveaways(self):
        stmt = select(Giveaway).where(Giveaway.is_on)
        result = self.session.exec(stmt).all()
        return result

    def set_giveaway_winner(self, giveaway_id: int, winners_id: list[int]):
        for winner in winners_id:
            stmt = (
                update(GiveawayUser)
                .where(GiveawayUser.giveaway_id == giveaway_id, GiveawayUser.user_id == winner)
                .values(is_winner=True)
            )
            self.session.exec(stmt)

        self.session.commit()

    def reset_giveaway_winner(self, giveaway_id: int):
        stmt = (
            update(GiveawayUser)
            .where(GiveawayUser.giveaway_id == giveaway_id)
            .values(is_winner=False)
            .where(GiveawayUser.is_winner)
        )
        self.session.exec(stmt)
        self.session.commit()


class ElectionRepository(BaseRepository):
    # * party
    def join_party(self, discord_id: int, party_id: int):
        up = UserParty(discord_id=discord_id, party_id=party_id)
        self.session.add(up)
        self.session.commit()

    def leave_party(self, discord_id: int, party_id: int):
        up = UserParty(discord_id=discord_id, party_id=party_id)
        self.session.delete(up)
        self.session.commit()

    def get_all_party_data(self):
        stmt = (
            select(Party, func.count(UserParty.party_id).label("member_count"))
            .join(UserParty, Party.party_id == UserParty.party_id, isouter=True)
            .group_by(Party.party_id)
            .order_by(Party.party_id)
        )
        result = self.session.exec(stmt).all()
        return result

    def get_user_party(self, discord_id: int):
        stmt = (
            select(Party)
            .select_from(UserParty)
            .join(Party, UserParty.party_id == Party.party_id, isouter=True)
            .where(UserParty.discord_id == discord_id)
        )
        result = self.session.exec(stmt).all()
        return result

    def get_party(self, party_id: int):
        stmt = select(Party).where(Party.party_id == party_id)
        result = self.session.exec(stmt).one_or_none()
        return result


class TwitchRepository(BaseRepository):
    # * twitch
    def get_bot_join_channel_all(self):
        stmt = select(TwitchBotJoinChannel)
        result = self.session.exec(stmt).all()
        return {i.twitch_id: i for i in result}

    def get_twitch_join_channel(self, twitch_id: int | str) -> TwitchBotJoinChannel | None:
        """查單一 Twitch 頻道的設定。每次都重讀資料庫，避開 scoped session 的 identity map 拿到舊設定。"""
        stmt = (
            select(TwitchBotJoinChannel)
            .where(TwitchBotJoinChannel.twitch_id == int(twitch_id))
            .execution_options(populate_existing=True)
        )
        return self.session.exec(stmt).one_or_none()

    def list_twitch_join_channels(self, offset: int, limit: int) -> tuple[list[TwitchBotJoinChannel], int]:
        """營運入口的頻道清單：第一次出現的時間新到舊（沒有時間的排最後），同時間依 twitch_id；回傳該頁與總筆數。"""
        total = self.session.exec(select(func.count()).select_from(TwitchBotJoinChannel)).one()
        stmt = (
            select(TwitchBotJoinChannel)
            .order_by(desc(TwitchBotJoinChannel.first_seen_at).nulls_last(), TwitchBotJoinChannel.twitch_id)  # pyright: ignore[reportArgumentType]
            .offset(offset)
            .limit(limit)
            .execution_options(populate_existing=True)
        )
        return list(self.session.exec(stmt).all()), total

    def list_enabled_channel_tokens(self) -> list[tuple[TwitchBotJoinChannel, OAuthToken | None]]:
        """營運入口的 token 統計：所有已啟用且沒停權的頻道與其實況主 token（沒有就是 None），排序同 `list_twitch_join_channels`。"""
        # 延遲 import：twitch_tokens 會 import sqldb，頂層會循環
        from starlib.twitch_tokens import BROADCASTER_CLIENT_SEQ

        credential_id = self.get_oauth_client(APIType.Twitch, BROADCASTER_CLIENT_SEQ).credential_id
        stmt = (
            select(TwitchBotJoinChannel, OAuthToken)
            .outerjoin(
                OAuthToken,
                and_(
                    OAuthToken.client_credential_id == credential_id,  # pyright: ignore[reportArgumentType]
                    OAuthToken.user_id == cast(TwitchBotJoinChannel.twitch_id, String),  # pyright: ignore[reportArgumentType]
                ),
            )
            .where(TwitchBotJoinChannel.state == "enabled", col(TwitchBotJoinChannel.banned_at).is_(None))
            .order_by(desc(TwitchBotJoinChannel.first_seen_at).nulls_last(), TwitchBotJoinChannel.twitch_id)  # pyright: ignore[reportArgumentType]
            .execution_options(populate_existing=True)
        )
        return [(channel, token) for channel, token in self.session.exec(stmt).all()]

    def list_chat_command_by_channel(self, channel_id: int):
        stmt = select(TwitchChatCommand).where(TwitchChatCommand.twitch_id == channel_id)
        result = self.session.exec(stmt).all()
        return result

    def get_chat_command(self, command: str, channel_id: int):
        stmt = select(TwitchChatCommand).where(
            TwitchChatCommand.twitch_id == channel_id, TwitchChatCommand.name == command
        )
        result = self.session.exec(stmt).one_or_none()
        return result

    @staticmethod
    def _transient_command(row: TwitchChatCommand) -> TwitchChatCommand:
        """與 session 無關的複本。快取存 session 內的 instance 會在 commit 後過期、session 釋放後拋 DetachedInstanceError。"""
        return TwitchChatCommand(**row.model_dump())

    @staticmethod
    def _command_index(rows) -> dict[str, TwitchChatCommand]:
        """一個頻道的指令索引：名稱與每個別名都指到同一個複本。"""
        index: dict[str, TwitchChatCommand] = {}
        for row in rows:
            command = SQLRepository._transient_command(row)
            index[row.name] = command
            for alias in row.aliases:
                index.setdefault(alias, command)
        return index

    def get_raw_chat_command_all(self):
        """全部頻道的指令，供快取載入：{twitch_id: {名稱或別名: 指令}}，指令是與 session 無關的複本。"""
        stmt = select(TwitchChatCommand)
        by_channel: dict[int, list[TwitchChatCommand]] = {}
        for row in self.session.exec(stmt).all():
            by_channel.setdefault(row.twitch_id, []).append(row)
        return {twitch_id: self._command_index(rows) for twitch_id, rows in by_channel.items()}

    def get_raw_chat_command_channel(self, twitch_id: int):
        """單一頻道的指令，形狀與 `get_raw_chat_command_all` 的單頻道部分相同：名稱或別名對指令複本。"""
        stmt = select(TwitchChatCommand).where(TwitchChatCommand.twitch_id == twitch_id)
        return self._command_index(self.session.exec(stmt).all())

    def lock_twitch_commands(self, twitch_id: int) -> None:
        """頻道自訂指令的寫入鎖（交易層級的 advisory lock），commit 或 rollback 時釋放。名稱與別名的重複檢查靠它。"""
        self._keep_transaction_open()
        self.session.connection().execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": twitch_id})

    def get_chat_command_names(self):
        stmt = select(TwitchChatCommand.twitch_id, TwitchChatCommand.name)
        return self.session.exec(stmt).all()

    # 以下新增的寫入函式都不 commit：由呼叫端提交，才能和 `twitch_audit.record_change` 在同一個交易。
    def save_twitch_chat_command(self, command: TwitchChatCommand) -> TwitchChatCommand:
        """新增或覆寫一個自訂指令（以 twitch_id 與 name 為準），並更新 updated_at。"""
        command.updated_at = nowtz()
        merged = self.session.merge(command)
        self.session.flush()
        return merged

    def delete_twitch_chat_command(self, twitch_id: int, name: str) -> bool:
        """刪除自訂指令，回傳是否真的刪到。"""
        result = self.session.exec(
            delete(TwitchChatCommand).where(TwitchChatCommand.twitch_id == twitch_id, TwitchChatCommand.name == name)
        )
        return result.rowcount > 0

    def increment_twitch_cmd_use_count(self, twitch_id: int, name: str) -> int | None:
        """指令的使用次數加一（不動 updated_at，免得觸發指令造成後台編輯衝突），回傳新的次數；指令不存在回 None。"""
        stmt = (
            update(TwitchChatCommand)
            .where(TwitchChatCommand.twitch_id == twitch_id, TwitchChatCommand.name == name)
            .values(use_count=TwitchChatCommand.use_count + 1)
            .returning(TwitchChatCommand.use_count)
        )
        return self.session.exec(stmt).scalar_one_or_none()

    def list_twitch_timers(self, twitch_id: int) -> list[TwitchTimer]:
        stmt = select(TwitchTimer).where(TwitchTimer.twitch_id == twitch_id).order_by(TwitchTimer.id)
        return list(self.session.exec(stmt).all())

    def get_twitch_timer(self, twitch_id: int, timer_id: int) -> TwitchTimer | None:
        stmt = select(TwitchTimer).where(TwitchTimer.twitch_id == twitch_id, TwitchTimer.id == timer_id)
        return self.session.exec(stmt).one_or_none()

    def save_twitch_timer(self, timer: TwitchTimer) -> TwitchTimer:
        """新增（id 為 None）或更新一則計時訊息，並更新 updated_at；回傳的物件已有 id。"""
        timer.updated_at = nowtz()
        merged = self.session.merge(timer)
        self.session.flush()
        return merged

    def delete_twitch_timer(self, twitch_id: int, timer_id: int) -> bool:
        result = self.session.exec(
            delete(TwitchTimer).where(TwitchTimer.twitch_id == twitch_id, TwitchTimer.id == timer_id)
        )
        return result.rowcount > 0

    def list_twitch_event_responses(self, twitch_id: int) -> list[TwitchEventResponse]:
        """該頻道有自訂過的事件回應；沒有資料列的種類視為開啟並使用預設文字。"""
        stmt = select(TwitchEventResponse).where(TwitchEventResponse.twitch_id == twitch_id)
        return list(self.session.exec(stmt).all())

    def get_twitch_event_response(self, twitch_id: int, event_kind: str) -> TwitchEventResponse | None:
        stmt = select(TwitchEventResponse).where(
            TwitchEventResponse.twitch_id == twitch_id, TwitchEventResponse.event_kind == event_kind
        )
        return self.session.exec(stmt).one_or_none()

    def save_twitch_event_response(self, response: TwitchEventResponse) -> TwitchEventResponse:
        response.updated_at = nowtz()
        merged = self.session.merge(response)
        self.session.flush()
        return merged

    def delete_twitch_event_response(self, twitch_id: int, event_kind: str) -> bool:
        """恢復預設就是刪除該列。"""
        result = self.session.exec(
            delete(TwitchEventResponse).where(
                TwitchEventResponse.twitch_id == twitch_id, TwitchEventResponse.event_kind == event_kind
            )
        )
        return result.rowcount > 0

    #: 每個頻道保留的擋下紀錄筆數
    AUTOMOD_BLOCK_KEEP = 100

    def add_twitch_automod_block(
        self, twitch_id: int, source_kind: str, source_key: str, text: str, reason: str
    ) -> None:
        """寫入一筆擋下紀錄並刪掉該頻道超出保留筆數的舊紀錄。自己 commit：發言被擋是獨立的一件事。"""
        self.session.add(
            TwitchAutomodBlock(
                twitch_id=twitch_id, source_kind=source_kind, source_key=source_key, text=text, reason=reason
            )
        )
        self.session.flush()
        keep = (
            select(TwitchAutomodBlock.id)
            .where(TwitchAutomodBlock.twitch_id == twitch_id)
            .order_by(desc(TwitchAutomodBlock.at), desc(TwitchAutomodBlock.id))
            .limit(self.AUTOMOD_BLOCK_KEEP)
        )
        self.session.exec(
            delete(TwitchAutomodBlock).where(
                TwitchAutomodBlock.twitch_id == twitch_id, TwitchAutomodBlock.id.not_in(keep)
            )
        )
        self.session.commit()

    def list_twitch_automod_blocks(self, twitch_id: int, limit: int = 20) -> list[TwitchAutomodBlock]:
        stmt = (
            select(TwitchAutomodBlock)
            .where(TwitchAutomodBlock.twitch_id == twitch_id)
            .order_by(desc(TwitchAutomodBlock.at), desc(TwitchAutomodBlock.id))
            .limit(limit)
        )
        return list(self.session.exec(stmt).all())

    def delete_twitch_channel_data(self, twitch_id: int) -> None:
        """刪除頻道的指令、計時訊息、事件回應、擋下紀錄、聊天室管理資料與點數。不 commit。

        修改紀錄保留；實況主 token 與頻道狀態交由刪除端點處理。
        """
        # 批次 DELETE 不會觸發 after_flush，需保留交易給呼叫端提交或回滾。
        self._keep_transaction_open()
        for model in (
            TwitchChatCommand,
            TwitchTimer,
            TwitchEventResponse,
            TwitchAutomodBlock,
            TwitchModerationFilter,
            TwitchModerationSetting,
            TwitchRegular,
            TwitchEnforcementLog,
        ):
            self.session.exec(delete(model).where(model.twitch_id == twitch_id))
        self.session.exec(delete(TwitchPoint).where(TwitchPoint.broadcaster_id == twitch_id))

    def get_twitch_point(self, twitch_id: int, broadcaster_id: int):
        stmt = select(TwitchPoint).where(
            TwitchPoint.twitch_id == twitch_id, TwitchPoint.broadcaster_id == broadcaster_id
        )
        result = self.session.exec(stmt).one_or_none()
        return result or TwitchPoint(twitch_id=twitch_id, broadcaster_id=broadcaster_id)

    def update_twitch_point(self, twitch_id: int, broadcaster_id: int, point: int):
        stmt = select(TwitchPoint).where(
            TwitchPoint.twitch_id == twitch_id, TwitchPoint.broadcaster_id == broadcaster_id
        )
        result = self.session.exec(stmt).one_or_none()
        if result:
            result.point += point
            self.session.merge(result)
        else:
            self.session.add(TwitchPoint(twitch_id=twitch_id, broadcaster_id=broadcaster_id, point=point))
        self.session.commit()


class RPGRepository(BaseRepository):
    def get_rpg_player(self, discord_id: int):
        stmt = select(RPGPlayer).where(RPGPlayer.discord_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result or RPGPlayer(discord_id=discord_id)

    def get_user_rpg(self, discord_id: int):
        stmt = select(RPGUser).where(RPGUser.discord_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result or RPGUser(discord_id=discord_id)

    def get_rpg_dungeon(self, dungeon_id: int):
        stmt = select(RPGDungeon).where(RPGDungeon.id == dungeon_id)
        result = self.session.exec(stmt).one()
        return result

    def get_monster(self, monster_id: int):
        stmt = select(Monster).where(Monster.id == monster_id)
        result = self.session.exec(stmt).one()
        return result

    def get_player_item(self, discord_id: int, item_id: int):
        stmt = select(RPGPlayerItem).where(RPGPlayerItem.discord_id == discord_id, RPGPlayerItem.item_id == item_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_player_equipments(self, discord_id: int):
        stmt = select(RPGEquipment).where(RPGEquipment.discord_id == discord_id)
        result = self.session.exec(stmt).all()
        return result


class TRPGRepository(BaseRepository):
    def get_trpg_plot(self, plot_id):
        stmt = select(TRPGStoryPlot).where(TRPGStoryPlot.id == plot_id)
        result = self.session.exec(stmt).one()
        return result

    def get_trpg_cheracter(self, discord_id):
        stmt = select(TRPGCharacter).where(TRPGCharacter.discord_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_trpg_cheracter_ability(self, discord_id, ability_id):
        stmt = select(TRPGCharacterAbility).where(
            TRPGCharacterAbility.discord_id == discord_id, TRPGCharacterAbility.ability_id == ability_id
        )
        result = self.session.exec(stmt).one()
        return result


class BackupRepository(BaseRepository):
    # * backup
    def backup_role(self, role: discord.Role, description: str = None):
        backup_role = BackupRole(
            role_id=role.id,
            role_name=role.name,
            created_at=convert_tz(role.created_at),
            guild_id=role.guild.id,
            colour_r=role.colour.r,
            colour_g=role.colour.g,
            colour_b=role.colour.b,
            description=description,
        )
        self.session.add(backup_role)
        for member in role.members:
            self.session.add(BackupRoleUser(role_id=role.id, discord_id=member.id))
        self.session.commit()

    def get_backup_roles_userlist(self, role_id: int):
        stmt = select(BackupRoleUser.discord_id).where(BackupRoleUser.role_id == role_id)
        result = self.session.exec(stmt).all()
        return result

    def get_all_backup_roles(self):
        stmt = select(BackupRole)
        result = self.session.exec(stmt).all()
        return result

    def backup_category(self, category: discord.CategoryChannel, description: str = None):
        backup_category = BackupCategory(
            category_id=category.id,
            name=category.name,
            created_at=convert_tz(category.created_at),
            guild_id=category.guild.id,
            description=description,
        )
        self.session.add(backup_category)
        self.session.commit()

    def backup_channel(self, channel: discord.abc.GuildChannel, description: str = None):
        backup_channel = BackupChannel(
            channel_id=channel.id,
            name=channel.name,
            created_at=convert_tz(channel.created_at),
            guild_id=channel.guild.id,
            category_id=channel.category_id,
            description=description,
        )
        self.session.add(backup_channel)
        self.session.commit()

    def backup_message(self, message: discord.Message, description: str = None):
        backup_message = BackupMessage(
            message_id=message.id,
            channel_id=message.channel.id,
            content=message.content,
            created_at=convert_tz(message.created_at),
            author_id=message.author.id,
            description=description,
        )
        self.session.add(backup_message)
        self.session.commit()

    def backup_messages(self, messages: list[discord.Message]):
        for message in messages:
            backup_message = BackupMessage(
                message_id=message.id,
                channel_id=message.channel.id,
                content=message.content,
                created_at=convert_tz(message.created_at),
                author_id=message.author.id,
                description=None,
            )
            self.session.add(backup_message)
        self.session.commit()

    def get_latest_guild_membership_events(self) -> list[GuildMembershipEvent]:
        """每個伺服器最後一筆加入或離開紀錄。"""
        stmt = (
            select(GuildMembershipEvent)
            .distinct(col(GuildMembershipEvent.guild_id))
            .order_by(
                col(GuildMembershipEvent.guild_id),
                col(GuildMembershipEvent.at).desc(),
                col(GuildMembershipEvent.id).desc(),
            )
        )
        return list(self.session.exec(stmt).all())

    def add_guild_membership_events(self, events: list[GuildMembershipEvent]) -> None:
        self.session.add_all(events)
        self.session.commit()

    def list_guild_membership_events(self, offset: int, limit: int) -> list[GuildMembershipEvent]:
        """伺服器加入、離開紀錄，新的在前。"""
        stmt = (
            select(GuildMembershipEvent)
            .order_by(col(GuildMembershipEvent.at).desc(), col(GuildMembershipEvent.id).desc())
            .offset(offset)
            .limit(limit)
        )
        return list(self.session.exec(stmt).all())

    def list_users_count_records(self, since: date) -> list[UsersCountRecord]:
        """每日使用者與伺服器數，舊的在前。"""
        stmt = (
            select(UsersCountRecord)
            .where(col(UsersCountRecord.record_date) >= since)
            .order_by(col(UsersCountRecord.record_date))
        )
        return list(self.session.exec(stmt).all())


class TokensRepository(BaseRepository):
    def get_google_credentials(self, scopes: list[str] = None, token_seq: int = 2):
        """
        Retrieve Google *OAuth2* credentials for API access.

        This method fetches a bot token for Google API and constructs OAuth2 credentials
        with the necessary parameters for Google Drive access.

        Args:
            token_seq (int, optional): The sequence number of the token to retrieve.
                                     Defaults to 2.

        Returns:
            Credentials: An OAuth2 credentials object.
        """
        client = self.get_oauth_client(APIType.Google, token_seq)
        token = self.get_bot_oauth_token(APIType.Google, token_seq)
        return Credentials(
            token=token.access_token,
            refresh_token=token.refresh_token,
            client_id=client.client_id,
            client_secret=client.client_secret,
            token_uri="https://oauth2.googleapis.com/token",  # noqa: S106  公開的 token 端點網址
            scopes=scopes or [],
            expiry=token.expires_at.astimezone(UTC).replace(tzinfo=None),
        )

    def get_google_client_config(self, token_seq: int = 3):
        """
        Retrieve Google OAuth2 client configuration used for authentication.
        Args:
            token_seq (int, optional): The token sequence number to use. Defaults to 3.
        Returns:
            dict: A dictionary containing Google OAuth2 client configuration with either
                  "installed" or "web" key structure, including client_id, client_secret,
                  and various OAuth2 URIs.
        """
        token = self.get_oauth_client(APIType.Google, token_seq)
        if token.grant_types == "installed":
            client_config = {
                "installed": {
                    "client_id": token.client_id,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                    "client_secret": token.client_secret,
                    "redirect_uris": ["http://localhost"],
                }
            }
        elif token.grant_types == "web":
            client_config = {
                "web": {
                    "client_id": token.client_id,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
                    "client_secret": token.client_secret,
                }
            }

        return client_config

    def get_credential(self, source: APIType, source_seq: int = 1):
        stmt = select(Credential).where(Credential.source == source, Credential.source_seq == source_seq)
        result = self.session.exec(stmt).one_or_none()
        return result

    def _read_credential(self, model, reader: str, source: APIType, source_seq: int):
        """憑證不存在或必要欄位是空字串，都拋 `FeatureNotConfiguredError`。"""
        stmt = (
            select(model)
            .join(Credential, model.credential_id == Credential.id)
            .where(Credential.source == source, Credential.source_seq == source_seq)
        )
        result = self.session.exec(stmt).one_or_none()
        if result is None or not all(getattr(result, field) for field in REQUIRED_FIELDS[reader]):
            raise FeatureNotConfiguredError(source, source_seq)
        return result

    def get_identifier_secret(self, source: APIType, source_seq: int = 1):
        return self._read_credential(IdentifierSecret, "get_identifier_secret", source, source_seq)

    def get_access_token(self, source: APIType, source_seq: int = 1):
        return self._read_credential(AccessToken, "get_access_token", source, source_seq)

    def get_oauth_client(self, source: APIType, source_seq: int = 1):
        return self._read_credential(OAuthClient, "get_oauth_client", source, source_seq)

    def get_oauth_token(self, user_id: str, credential_id: int):
        stmt = select(OAuthToken).where(OAuthToken.client_credential_id == credential_id, OAuthToken.user_id == user_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_bot_oauth_token(self, source: APIType, source_seq: int = 1):
        stmt = (
            select(OAuthToken)
            .join(Credential, OAuthToken.client_credential_id == Credential.id)
            .where(Credential.source == source, Credential.source_seq == source_seq)
        )
        result = self.session.exec(stmt).one()
        return result

    def get_websub_config(self, source: APIType, source_seq: int = 1):
        return self._read_credential(WebSubConfig, "get_websub_config", source, source_seq)


class CacheRepository(BaseRepository):
    def set_community_caches(self, type: NotifyCommunityType, data: dict[str, datetime | None]):
        """批量設定社群快取"""
        for community_id, value in data.items():
            cache = CommunityCache(community_id=community_id, notify_type=type, value=value)
            if value is None:
                self.session.exec(
                    delete(CommunityCache).where(
                        CommunityCache.community_id == community_id, CommunityCache.notify_type == type
                    )
                )
            else:
                self.session.merge(cache)
        self.session.commit()

    def set_community_cache(self, type: NotifyCommunityType, community_id: str, value: datetime | None):
        """設定社群快取"""
        if value is None:
            self.session.exec(
                delete(CommunityCache).where(
                    CommunityCache.community_id == community_id, CommunityCache.notify_type == type
                )
            )
        else:
            cache = CommunityCache(community_id=community_id, notify_type=type, value=value)
            self.session.merge(cache)
        self.session.commit()

    def claim_community_cache(self, type: NotifyCommunityType, community_id: str, value: datetime) -> bool:
        """僅在 value 比現有快取新時原子地更新快取，回傳是否搶佔成功（用於避免多個來源重複通知）"""
        stmt = pg_insert(CommunityCache).values(notify_type=type, community_id=community_id, value=value)
        stmt = stmt.on_conflict_do_update(
            index_elements=[CommunityCache.notify_type, CommunityCache.community_id],
            set_={"value": stmt.excluded.value},
            where=CommunityCache.value < stmt.excluded.value,
        ).returning(CommunityCache.community_id)
        # 驅動的 rowcount 不可靠（回傳 -1），改用 RETURNING 判斷是否有寫入
        claimed = self.session.execute(stmt).first() is not None
        self.session.commit()
        return claimed

    def claim_twitch_live(self, community_id: str, started_at: datetime) -> bool:
        """原子地搶佔 Twitch 開台通知：沒有紀錄、紀錄為空值、或紀錄的開台時間比 started_at 舊時才算搶到。
        與 claim_community_cache 不同，空值算搶到（YouTube 的搶佔維持不變）。"""
        stmt = pg_insert(CommunityCache).values(
            notify_type=NotifyCommunityType.TwitchLive, community_id=community_id, value=started_at
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[CommunityCache.notify_type, CommunityCache.community_id],
            set_={"value": stmt.excluded.value},
            where=or_(CommunityCache.value.is_(None), CommunityCache.value < stmt.excluded.value),
        ).returning(CommunityCache.community_id)
        claimed = self.session.execute(stmt).first() is not None
        self.session.commit()
        return claimed

    def clear_twitch_live(self, community_id: str, offline_at: datetime) -> None:
        """清除 Twitch 開台紀錄，只在紀錄的開台時間早於 offline_at（或為空值）時才清，避免清掉較晚的新開台。"""
        self.session.exec(
            delete(CommunityCache).where(
                CommunityCache.notify_type == NotifyCommunityType.TwitchLive,
                CommunityCache.community_id == community_id,
                or_(CommunityCache.value.is_(None), CommunityCache.value < offline_at),
            )
        )
        self.session.commit()

    def add_community_cache(self, type: NotifyCommunityType, community_id: str, value: datetime | None):
        """新增社群快取"""
        cache = CommunityCache(community_id=community_id, notify_type=type, value=value)
        try:
            self.session.add(cache)
            self.session.commit()
        except IntegrityError:
            self.session.rollback()

    def get_community_cache(self, type: NotifyCommunityType, community_id: str):
        """取得社群快取"""
        stmt = select(CommunityCache).where(
            CommunityCache.notify_type == type, CommunityCache.community_id == community_id
        )
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_community_caches(self, type: NotifyCommunityType):
        stmt = (
            select(NotifyCommunity.community_id, CommunityCache)
            .select_from(NotifyCommunity)
            .join(
                CommunityCache,
                and_(
                    NotifyCommunity.community_id == CommunityCache.community_id,
                    NotifyCommunity.notify_type == CommunityCache.notify_type,
                ),
                isouter=True,
            )
            .where(NotifyCommunity.notify_type == type)
            .distinct()
        )
        result = self.session.exec(stmt).all()
        return {i[0]: i[1] for i in result}

    def get_community_cache_with_default(self, type: NotifyCommunityType, community_id: str):
        """取得指定社群的快取"""
        stmt = select(CommunityCache).where(
            CommunityCache.notify_type == type, CommunityCache.community_id == community_id
        )
        result = self.session.exec(stmt).one_or_none()
        return result or CommunityCache(
            community_id=community_id, notify_type=type, value=datetime.min.replace(tzinfo=UTC)
        )

    def set_notify_cache(self, type: NotifyChannelType, value: datetime | None):
        """設定通知快取"""
        if value is None:
            self.session.exec(delete(NotifyCache).where(NotifyCache.notify_type == type))
        else:
            cache = NotifyCache(notify_type=type, value=value)
            self.session.merge(cache)
        self.session.commit()

    def get_notify_cache(self, type: NotifyChannelType):
        """取得通知快取"""
        stmt = select(NotifyCache).where(NotifyCache.notify_type == type)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_yt_cache(self, video_id: str):
        """取得YouTube快取"""
        stmt = select(YoutubeCache).where(YoutubeCache.video_id == video_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def add_yt_cache(self, video_id: str, scheduled_live_start: datetime):
        """新增YouTube快取"""
        cache = YoutubeCache(video_id=video_id, scheduled_live_start=scheduled_live_start)
        try:
            self.session.add(cache)
            self.session.commit()
        except IntegrityError:
            self.session.rollback()

    def remove_yt_cache(self, video_id: str):
        """移除YouTube快取"""
        stmt = delete(YoutubeCache).where(YoutubeCache.video_id == video_id)
        self.session.exec(stmt)
        self.session.commit()

    def get_lol_cache(self, puuid: str):
        """取得LOL快取"""
        stmt = select(LOLGameCache).where(LOLGameCache.puuid == puuid)
        result = self.session.exec(stmt).one_or_none()
        return result


class NetworkRepository(BaseRepository):
    def get_registed_ips_last_seen(self, ip: str | IPv4Network):
        stmt = select(UserIPDetails).where(UserIPDetails.ip == str(ip), UserIPDetails.discord_id.is_not(None))
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_user_ip_details(self, discord_id: int):
        stmt = select(UserIPDetails).where(UserIPDetails.discord_id == discord_id)
        result = self.session.exec(stmt).all()
        return result

    def get_active_ips(self, active_threshold: datetime = datetime.min.replace(tzinfo=UTC)):
        stmt = select(UserIPDetails).where(UserIPDetails.last_seen > active_threshold)
        result = self.session.exec(stmt).all()
        return result


class VIPRepository(BaseRepository):
    def get_vip(self, discord_id: int):
        stmt = select(HappycampVIP).where(HappycampVIP.discord_id == discord_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_form(self, form_id: int):
        stmt = select(HappycampApplicationForm).where(HappycampApplicationForm.form_id == form_id)
        result = self.session.exec(stmt).one_or_none()
        return result

    def get_vip_channels(self):
        stmt = select(HappycampVIPChannel)
        result = self.session.exec(stmt).all()
        return result


class GuildSettingRepository(BaseRepository):
    def get_guild_setting(self, guild_id: int):
        stmt = select(GuildSetting).where(GuildSetting.guild_id == guild_id)
        result = self.session.exec(stmt).one_or_none()
        return result or GuildSetting(guild_id=guild_id)

    def get_guild_setting_fresh(self, guild_id: int) -> GuildSetting | None:
        """後台用：讀得到其他 thread 剛寫入的值（populate_existing）；沒有設定列回 None。"""
        stmt = select(GuildSetting).where(GuildSetting.guild_id == guild_id).execution_options(populate_existing=True)
        return self.session.exec(stmt).one_or_none()

    def insert_guild_setting(self, guild_id: int, values: dict[str, int | bool | None]):
        """後台用：只新增不覆蓋的設定列，values 的鍵是 GuildSetting 的欄位。

        Raises:
            DataExistError: 這個伺服器已有設定列。
        """
        self.session.add(GuildSetting(guild_id=guild_id, **values))
        try:
            self.session.commit()
        except IntegrityError as e:
            self.session.rollback()
            # 只有主鍵（unique violation, 23505）衝突才算已存在，其他約束錯誤照實往外拋
            if getattr(e.orig, "sqlstate", None) != "23505":
                raise
            raise DataExistError(original=e) from e

    #: 資料庫允許 NULL，但 NULL 與預設值同義的欄位：條件式寫入比對時 NULL 視為預設值
    _NULL_DEFAULTS: dict[str, int | bool] = {
        "voice_time_counter": False,
        "timeout_after_warning_times": AUTO_TIMEOUT_DEFAULT_TIMES,
        "auto_timeout_seconds": AUTO_TIMEOUT_DEFAULT_SECONDS,
    }

    def update_guild_setting_if(
        self, guild_id: int, original: dict[str, int | bool | None], values: dict[str, int | bool | None]
    ) -> int:
        """後台用：資料庫目前的值等於 original 才更新 values 裡的欄位（比對與寫入在同一條 SQL），回傳影響的列數，0 表示已被改過或沒有設定列。

        original、values 的鍵是 GuildSetting 的欄位；NULL 也能比對，`_NULL_DEFAULTS` 裡的欄位 NULL 視為預設值。
        """
        conditions = [GuildSetting.guild_id == guild_id]
        for field, value in original.items():
            column = getattr(GuildSetting, field)
            if field in self._NULL_DEFAULTS:
                column = func.coalesce(column, self._NULL_DEFAULTS[field])
            conditions.append(column.is_not_distinct_from(value))
        count = self.session.exec(update(GuildSetting).where(*conditions).values(**values)).rowcount
        self.session.commit()
        return count

    def upsert_guild_setting(self, guild_id: int, values: dict[str, int | bool | None]) -> None:
        """指令用：沒有設定列就新增，有就只更新 values 裡的欄位（無衝突比對）。"""
        stmt = pg_insert(GuildSetting).values(guild_id=guild_id, **values)
        stmt = (
            stmt.on_conflict_do_update(index_elements=[GuildSetting.guild_id], set_=values)
            if values
            else stmt.on_conflict_do_nothing()
        )
        self.session.exec(stmt)
        self.session.commit()

    def get_voice_time_counter_guilds(self):
        stmt = select(GuildSetting.guild_id).where(GuildSetting.voice_time_counter)
        result = self.session.exec(stmt).all()
        return list(result) if result else []

    def get_voice_time(self, discord_id: int, guild_id: int):
        stmt = select(VoiceTime).where(VoiceTime.discord_id == discord_id, VoiceTime.guild_id == guild_id)
        result = self.session.exec(stmt).one_or_none()
        return result or VoiceTime(discord_id=discord_id, guild_id=guild_id)

    def list_voice_times(self, discord_id: int) -> list[VoiceTime]:
        """該 Discord 在所有伺服器的語音時數，由多到少。"""
        stmt = (
            select(VoiceTime)
            .where(VoiceTime.discord_id == discord_id)
            .order_by(desc(VoiceTime.total_minute), VoiceTime.guild_id)
        )
        return list(self.session.exec(stmt.execution_options(populate_existing=True)).all())

    def get_voice_times(self, discord_ids: list[int], guild_id: int):
        stmt = select(VoiceTime).where(VoiceTime.discord_id.in_(discord_ids), VoiceTime.guild_id == guild_id)
        result = self.session.exec(stmt).all()
        return {i.discord_id: i for i in result}

    def get_voice_time_leaderboard(self, guild_id: int, limit: int | None = 10):
        """伺服器的語音時數由多到少；limit 為 None 時列出全部。"""
        stmt = (
            select(VoiceTime).where(VoiceTime.guild_id == guild_id).order_by(desc(VoiceTime.total_minute)).limit(limit)
        )
        result = self.session.exec(stmt).all()
        return result

    def get_enable_drive_share_guilds(self):
        stmt = select(GuildInternalConfig.guild_id).where(GuildInternalConfig.enable_drive_share)
        result = self.session.exec(stmt).all()
        return list(result) if result else []

    def get_enable_mcserver_guilds(self):
        stmt = select(GuildInternalConfig.guild_id).where(GuildInternalConfig.enable_mcserver)
        result = self.session.exec(stmt).all()
        return list(result) if result else []


class MusicPlaylistRepository(BaseRepository):
    def get_music_playlists(self, user_id: UUID) -> list[MusicPlaylist]:
        stmt = select(MusicPlaylist).where(MusicPlaylist.user_id == user_id).order_by(MusicPlaylist.id)
        return list(self.session.exec(stmt).all())

    def get_music_playlist(self, user_id: UUID, name: str) -> MusicPlaylist | None:
        stmt = select(MusicPlaylist).where(MusicPlaylist.user_id == user_id, MusicPlaylist.name == name)
        return self.session.exec(stmt).one_or_none()

    def get_music_playlist_by_id(self, playlist_id: int) -> MusicPlaylist | None:
        """依 id 取得歌單；一律重新讀資料庫，不用 session 裡快取的舊值。"""
        stmt = select(MusicPlaylist).where(MusicPlaylist.id == playlist_id).execution_options(populate_existing=True)
        return self.session.exec(stmt).one_or_none()

    def get_music_playlist_song_counts(self, user_id: UUID) -> dict[int, int]:
        """取得使用者每個歌單的歌曲數（playlist_id → 數量）"""
        stmt = (
            select(MusicPlaylistSong.playlist_id, func.count())
            .join(MusicPlaylist, MusicPlaylist.id == MusicPlaylistSong.playlist_id)
            .where(MusicPlaylist.user_id == user_id)
            .group_by(MusicPlaylistSong.playlist_id)
        )
        return {playlist_id: count for playlist_id, count in self.session.exec(stmt).all()}

    def create_music_playlist(self, user_id: UUID, name: str) -> MusicPlaylist:
        playlist = MusicPlaylist(user_id=user_id, name=name)
        self.add(playlist)
        return playlist

    def _bump_music_playlist(self, playlist_id: int) -> None:
        """歌單、歌曲或來源有寫入時加一版；不 commit，和那次寫入在同一個交易裡。"""
        self.session.exec(
            update(MusicPlaylist).where(MusicPlaylist.id == playlist_id).values(version=MusicPlaylist.version + 1)
        )

    def _lock_music_playlist(self, playlist_id: int, expected_version: int | None) -> None:
        """鎖住歌單那一列；`expected_version` 不為 None 時另外要求版本相符，否則拋 MusicPlaylistConflict。

        一律取鎖（不帶版本的指令端寫入也是），同一份歌單的寫入才會排隊；鎖在 commit 或 rollback 才釋放。
        """
        stmt = select(MusicPlaylist.version).where(MusicPlaylist.id == playlist_id).with_for_update()
        self._keep_transaction_open()
        current = self.session.exec(stmt).first()
        if expected_version is not None and current != expected_version:
            self.session.rollback()  # 不寫入就不留著鎖
            raise MusicPlaylistConflict(deleted=current is None)

    @contextmanager
    def lock_music_playlist(self, playlist_id: int, expected_version: int | None = None):
        """先鎖歌單再檢查與寫入：區塊內的讀取（上限、來源是否已存在）與寫入同一個交易，不會被並行的寫入插隊。

        區塊內的寫入方法自己會 commit；正常離開時再 commit 一次（沒有寫入也要放掉鎖），拋例外時 rollback。
        """
        try:
            self._lock_music_playlist(playlist_id, expected_version)
            yield
            self.session.commit()
        except BaseException:
            self.session.rollback()
            raise

    @contextmanager
    def lock_music_playlist_names(self, user_id: UUID):
        """鎖住這位使用者的歌單名稱空間：建立、改名前先取鎖再檢查重名與數量上限，不會並行撞到唯一鍵。

        與 merge_user_data 用同一把鎖，合併中的改名不會和網頁或指令的建立、改名交錯。
        """
        try:
            self._advisory_lock_user(user_id)
            yield
            self.session.commit()
        except BaseException:
            self.session.rollback()
            raise

    def rename_music_playlist(self, playlist_id: int, name: str, expected_version: int | None = None) -> None:
        self._lock_music_playlist(playlist_id, expected_version)
        self.session.exec(
            update(MusicPlaylist)
            .where(MusicPlaylist.id == playlist_id)
            .values(name=name, version=MusicPlaylist.version + 1)
        )
        self.commit()

    def delete_music_playlist(self, playlist_id: int, expected_version: int | None = None):
        self._lock_music_playlist(playlist_id, expected_version)
        self.session.exec(delete(MusicPlaylistSong).where(MusicPlaylistSong.playlist_id == playlist_id))
        self.session.exec(delete(MusicPlaylistSource).where(MusicPlaylistSource.playlist_id == playlist_id))
        self.session.exec(delete(MusicPlaylist).where(MusicPlaylist.id == playlist_id))
        self.commit()

    def get_music_playlist_sources(self, playlist_id: int) -> list[MusicPlaylistSource]:
        stmt = (
            select(MusicPlaylistSource)
            .where(MusicPlaylistSource.playlist_id == playlist_id)
            .order_by(MusicPlaylistSource.id)
        )
        return list(self.session.exec(stmt).all())

    def get_music_playlist_source(self, playlist_id: int, url: str) -> MusicPlaylistSource | None:
        stmt = select(MusicPlaylistSource).where(
            MusicPlaylistSource.playlist_id == playlist_id, MusicPlaylistSource.url == url
        )
        return self.session.exec(stmt).one_or_none()

    def import_music_playlist_source(
        self,
        playlist_id: int,
        url: str,
        title: str | None,
        songs: list[tuple[str, str, int | None]],
        expected_version: int | None = None,
    ) -> MusicPlaylistSource:
        """建立來源並把它的歌曲接在歌單尾端，整件事在同一個交易裡完成。"""
        self._lock_music_playlist(playlist_id, expected_version)
        source = MusicPlaylistSource(playlist_id=playlist_id, url=url, title=title)
        self.session.add(source)
        self.session.flush()
        self._append_music_playlist_songs(playlist_id, songs, source.id)
        self._bump_music_playlist(playlist_id)
        self.commit()
        return source

    def _replace_source_songs(
        self, source: MusicPlaylistSource, songs: list[tuple[str, str, int | None]], title: str | None
    ) -> tuple[int, int]:
        """替換單一來源的歌曲但不 commit，也不遞增版本；呼叫端負責。"""
        current = self.get_music_playlist_songs(source.playlist_id)
        remaining: dict[str, deque[MusicPlaylistSong]] = defaultdict(deque)
        for song in current:
            if song.source_id == source.id:
                remaining[song.url].append(song)

        new: list[MusicPlaylistSong] = []
        added = 0
        for url, song_title, duration in songs:
            if remaining[url]:
                song = remaining[url].popleft()
                song.title = song_title
                song.duration = duration
            else:
                song = MusicPlaylistSong(
                    playlist_id=source.playlist_id,
                    source_id=source.id,
                    position=0,
                    url=url,
                    title=song_title,
                    duration=duration,
                )
                added += 1
            new.append(song)
        stale = [song for rows in remaining.values() for song in rows]

        ordered: list[MusicPlaylistSong] = []
        inserted = False
        for song in current:
            if song.source_id == source.id:
                if not inserted:
                    ordered.extend(new)
                    inserted = True
                continue
            ordered.append(song)
        if not inserted:
            ordered.extend(new)

        for song in stale:
            self.session.delete(song)
        for position, song in enumerate(ordered):
            song.position = position
            self.session.add(song)
        source.synced_at = nowtz()
        if title:
            source.title = title
        self.session.add(source)
        return added, len(stale)

    def sync_music_playlist_sources(
        self,
        playlist_id: int,
        updates: list[tuple[MusicPlaylistSource, list[tuple[str, str, int | None]], str | None]],
        max_songs: int,
        expected_version: int | None = None,
    ) -> list[tuple[int, int, int]]:
        """
        一次替換多個來源的歌曲，整件事在同一個交易、同一次版本遞增完成。歌單總數不超過 max_songs，超過的部分捨棄。

        :param updates: (來源, 重新擷取的歌曲, 新的來源標題)
        :return: 每個來源的 (新增數, 移除數, 因上限捨棄數)
        """
        self._lock_music_playlist(playlist_id, expected_version)
        results = []
        for source, songs, title in updates:
            current = self.get_music_playlist_songs(playlist_id)
            old_count = sum(1 for song in current if song.source_id == source.id)
            room = max(max_songs - len(current) + old_count, 0)
            to_save = songs[:room]
            added, removed = self._replace_source_songs(source, to_save, title)
            results.append((added, removed, len(songs) - len(to_save)))
        if updates:
            self._bump_music_playlist(playlist_id)
        self.commit()
        return results

    def get_music_playlist_songs(self, playlist_id: int) -> list[MusicPlaylistSong]:
        stmt = (
            select(MusicPlaylistSong)
            .where(MusicPlaylistSong.playlist_id == playlist_id)
            .order_by(MusicPlaylistSong.position)
        )
        return list(self.session.exec(stmt).all())

    def count_music_playlist_songs(self, playlist_id: int) -> int:
        stmt = select(func.count()).select_from(MusicPlaylistSong).where(MusicPlaylistSong.playlist_id == playlist_id)
        return self.session.exec(stmt).one()

    def _append_music_playlist_songs(
        self, playlist_id: int, songs: list[tuple[str, str, int | None]], source_id: int | None
    ) -> None:
        stmt = select(func.max(MusicPlaylistSong.position)).where(MusicPlaylistSong.playlist_id == playlist_id)
        last_position = self.session.exec(stmt).one()
        start = 0 if last_position is None else last_position + 1
        for i, (url, title, duration) in enumerate(songs):
            self.session.add(
                MusicPlaylistSong(
                    playlist_id=playlist_id,
                    source_id=source_id,
                    position=start + i,
                    url=url,
                    title=title,
                    duration=duration,
                )
            )

    def add_music_playlist_songs(
        self,
        playlist_id: int,
        songs: list[tuple[str, str, int | None]],
        source_id: int | None = None,
        expected_version: int | None = None,
    ):
        """將歌曲 (url, title, duration) 依序接在歌單尾端；source_id 為歌曲來自的外部歌單"""
        if not songs:
            return
        self._lock_music_playlist(playlist_id, expected_version)
        self._append_music_playlist_songs(playlist_id, songs, source_id)
        self._bump_music_playlist(playlist_id)
        self.commit()

    def remove_music_playlist_song(self, playlist_id: int, index: int) -> MusicPlaylistSong | None:
        """刪除歌單第 index 首（從 0 起算）並重新編排順序，回傳被刪除的歌曲；編號超出範圍回 None"""
        with self.lock_music_playlist(playlist_id):  # 編號超出範圍而提早 return 時也要放掉鎖
            songs = self.get_music_playlist_songs(playlist_id)
            if not 0 <= index < len(songs):
                return None
            removed = songs.pop(index)
            self.session.delete(removed)
            for position, song in enumerate(songs):
                song.position = position
            self._bump_music_playlist(playlist_id)
            self.commit()
            return removed

    def remove_music_playlist_songs(
        self, playlist_id: int, song_ids: list[int], expected_version: int | None = None
    ) -> int:
        """刪除指定的歌曲並重新編排順序，回傳實際刪除的數量；不在這份歌單裡的 id 忽略。"""
        self._lock_music_playlist(playlist_id, expected_version)
        targets = set(song_ids)
        kept: list[MusicPlaylistSong] = []
        removed = 0
        for song in self.get_music_playlist_songs(playlist_id):
            if song.id in targets:
                self.session.delete(song)
                removed += 1
            else:
                kept.append(song)
        for position, song in enumerate(kept):
            song.position = position
        if removed:
            self._bump_music_playlist(playlist_id)
        self.commit()
        return removed

    def reorder_music_playlist_songs(
        self, playlist_id: int, song_ids: list[int], expected_version: int | None = None
    ) -> None:
        """依 song_ids 的順序重排；必須剛好是歌單目前所有歌曲的 id，否則拋 ValueError。"""
        with self.lock_music_playlist(playlist_id, expected_version):
            songs = {song.id: song for song in self.get_music_playlist_songs(playlist_id)}
            if len(song_ids) != len(songs) or set(song_ids) != songs.keys():
                raise ValueError("song_ids does not match the playlist songs")
            for position, song_id in enumerate(song_ids):
                songs[song_id].position = position
            self._bump_music_playlist(playlist_id)
            self.commit()


class PublicProfileRepository(BaseRepository):
    """公開頁設定與公開頁用的統計（T-11）"""

    def get_public_profile(self, user_id: UUID) -> PublicProfile | None:
        return self.session.get(PublicProfile, user_id, populate_existing=True)

    def save_public_profile(self, user_id: UUID, enabled: bool, sections: list[str]) -> PublicProfile:
        stmt = pg_insert(PublicProfile).values(user_id=user_id, enabled=enabled, sections=sections)
        stmt = stmt.on_conflict_do_update(
            index_elements=[PublicProfile.user_id], set_={"enabled": enabled, "sections": sections}
        )
        self.session.exec(stmt)
        self.commit()
        return self.session.get(PublicProfile, user_id, populate_existing=True)

    def get_voice_total_minutes(self, discord_id: int) -> int:
        """該 Discord 在所有伺服器的語音總分鐘數（與 list_voice_times 逐筆取整後相加的結果一致）。"""
        return sum(int(v.total_minute.total_seconds() // 60) for v in self.list_voice_times(discord_id))

    def count_user_participation(self, discord_id: int) -> dict[str, int]:
        """該 Discord 參與過的投票（複選算一次）、賭盤、抽獎次數，與個人區紀錄的 total 一致。"""
        return {
            "polls": self.session.exec(
                select(func.count(func.distinct(UserPoll.poll_id))).where(UserPoll.discord_id == discord_id)
            ).one(),
            "bets": self.session.exec(
                select(func.count()).select_from(UserBet).where(UserBet.discord_id == discord_id)
            ).one(),
            "giveaways": self.session.exec(
                select(func.count()).select_from(GiveawayUser).where(GiveawayUser.user_id == discord_id)
            ).one(),
        }


class WebsiteStatsRepository(BaseRepository):
    """網站個人區的每週使用與連結入口點擊統計（T-10）"""

    def record_website_activity(self, week_start: date, discord_id: int) -> None:
        """記下這個 Discord 本週有使用網站；已記錄過則不動（linked 維持原值）。"""
        stmt = (
            pg_insert(WebsiteWeeklyActivity)
            .values(week_start=week_start, discord_id=discord_id)
            .on_conflict_do_nothing()
        )
        self.session.exec(stmt)
        self.commit()

    def add_website_link_click(self, week_start: date) -> None:
        stmt = pg_insert(WebsiteLinkClick).values(week_start=week_start, count=1)
        stmt = stmt.on_conflict_do_update(
            index_elements=[WebsiteLinkClick.week_start], set_={"count": WebsiteLinkClick.count + 1}
        )
        self.session.exec(stmt)
        self.commit()

    def get_unsettled_website_activity(self, before: date) -> list[tuple[date, int]]:
        """已結束（week_start 早於 before）而 linked 仍為 null 的列。"""
        stmt = (
            select(WebsiteWeeklyActivity.week_start, WebsiteWeeklyActivity.discord_id)
            .where(WebsiteWeeklyActivity.week_start < before, WebsiteWeeklyActivity.linked.is_(None))  # pyright: ignore[reportOptionalMemberAccess]
            .order_by(WebsiteWeeklyActivity.week_start, WebsiteWeeklyActivity.discord_id)
        )
        return [(row[0], row[1]) for row in self.session.exec(stmt).all()]

    def set_website_activity_linked(self, week_start: date, discord_id: int, linked: bool) -> None:
        stmt = (
            update(WebsiteWeeklyActivity)
            .where(WebsiteWeeklyActivity.week_start == week_start, WebsiteWeeklyActivity.discord_id == discord_id)  # pyright: ignore[reportArgumentType]
            .values(linked=linked)
        )
        self.session.exec(stmt)
        self.commit()

    def get_website_weekly_stats(self, since: date) -> list[tuple[date, int, int, int, int]]:
        """week_start 不早於 since 的每週統計，新到舊：(week_start, 使用帳號數, 已連結數, 尚未計算數, 點擊次數)。"""
        activity = (
            select(
                WebsiteWeeklyActivity.week_start,
                func.count().label("total"),
                func.count().filter(WebsiteWeeklyActivity.linked.is_(True)).label("linked"),  # pyright: ignore[reportOptionalMemberAccess]
                func.count().filter(WebsiteWeeklyActivity.linked.is_(None)).label("pending"),  # pyright: ignore[reportOptionalMemberAccess]
            )
            .where(WebsiteWeeklyActivity.week_start >= since)
            .group_by(WebsiteWeeklyActivity.week_start)
        )
        weeks: dict[date, list[int]] = {
            row[0]: [row[1], row[2], row[3], 0] for row in self.session.exec(activity).all()
        }
        for row in self.session.exec(
            select(WebsiteLinkClick.week_start, WebsiteLinkClick.count).where(WebsiteLinkClick.week_start >= since)
        ).all():
            weeks.setdefault(row[0], [0, 0, 0, 0])[3] = row[1]
        return [(week, *values) for week, values in sorted(weeks.items(), reverse=True)]  # pyright: ignore[reportReturnType]


class RuntimeConfigRepository(BaseRepository):
    @staticmethod
    def _get_bot_runtime_config_id(bot_code: str | int) -> int:
        try:
            return int(bot_code)
        except (TypeError, ValueError) as exc:
            raise RuntimeError(f"Invalid bot code: {bot_code}") from exc

    def get_bot_activity(self, bot_code: str | int) -> str:
        config_id = self._get_bot_runtime_config_id(bot_code)
        config = self.session.get(BotRuntimeConfig, config_id)
        if not config or not config.activity:
            raise RuntimeError(f"Missing SQL config key: activity (bot_code={config_id})")
        return config.activity

    def set_bot_activity(self, bot_code: str | int, activity: str) -> BotRuntimeConfig:
        config_id = self._get_bot_runtime_config_id(bot_code)
        config = self.session.merge(BotRuntimeConfig(id=config_id, activity=activity, updated_at=nowtz()))
        self.session.commit()
        return config


class TestRepository(BaseRepository):
    pass


# class MYSQLElectionSystem(MySQLBaseModel):
#     def add_election(self,discord_id:int,session:int,position,represent_party_id:int=None):
#         position = Position(position)
#         self.cursor.execute(f"INSERT INTO `database`.`candidate_list` VALUES(%s,%s,%s,%s);",(discord_id,session,position.value,represent_party_id))
#         self.connection.commit()

#     def remove_election(self,discord_id:int,session:int,position=None):
#         if position:
#             position = Position(position)
#             self.cursor.execute(f"DELETE FROM `database`.`candidate_list` WHERE `discord_id` = %s AND `session` = %s AND `position` = %s;",(discord_id,session,position.value))
#         else:
#             self.cursor.execute(f"DELETE FROM `database`.`candidate_list` WHERE `discord_id` = %s AND `session` = %s;",(discord_id,session))
#         self.connection.commit()

#     def get_election_by_session(self,session:int):
#         self.cursor.execute(f"SELECT * FROM `database`.`candidate_list` WHERE session = {session};")
#         records = self.cursor.fetchall()
#         return records

#     def get_election_full_by_session(self,session:int):
#         self.cursor.execute(f"""
#             SELECT
#                 cl.discord_id,
#                 cl.session,
#                 cl.position,
#                 COALESCE(cl.represent_party_id, up.party_id) AS party_id,
#                 pd.party_name,
#                 pd.role_id
#             FROM
#                 `database`.`candidate_list` cl
#                     LEFT JOIN
#                 `stardb_user`.`user_party` up ON cl.discord_id = up.discord_id
#                     LEFT JOIN
#                 `database`.`party_data` pd ON COALESCE(cl.represent_party_id, up.party_id) = pd.party_id
#             WHERE
#                 session = {session};
#         """)
#         return self.cursor.fetchall()

#     def get_election_by_session_position(self,session:int,position=str):
#         position = Position(position)
#         self.cursor.execute(f"SELECT * FROM `database`.`candidate_list` WHERE session = {session} AND position = {position.value};")
#         records = self.cursor.fetchall()
#         return records

#     def get_election_count(self,session:int):
#         self.cursor.execute(f"SELECT position,count(*) AS count FROM `database`.`candidate_list` WHERE session = {session} GROUP BY position ORDER BY `position`;")
#         records = self.cursor.fetchall()
#         return records

#     def add_official(self, discord_id, session, position):
#         self.cursor.execute(f"INSERT INTO `database`.`official_list` VALUES(%s,%s,%s);",(discord_id,session,position))
#         self.connection.commit()

#     def add_officials(self, lst:list[list[int, int, int]]):
#         self.cursor.executemany(f"INSERT INTO `database`.`official_list` VALUES(%s,%s,%s);",lst)
#         self.connection.commit()

#     def join_party(self,discord_id:int,party_id:int):
#         self.cursor.execute(f"INSERT INTO `stardb_user`.`user_party` VALUES(%s,%s);",(discord_id,party_id))
#         self.connection.commit()

#     def leave_party(self,discord_id:int,party_id:int):
#         self.cursor.execute(f"DELETE FROM `stardb_user`.`user_party` WHERE `discord_id` = %s AND `party_id` = %s;",(discord_id,party_id))
#         self.connection.commit()

#     def get_all_party_data(self):
#         self.cursor.execute(f"""
#             SELECT
#                 `party_data`.*, COUNT(`user_party`.party_id) AS member_count
#             FROM
#                 `database`.`party_data`
#                     LEFT JOIN
#                 `stardb_user`.`user_party` ON party_data.party_id = user_party.party_id
#             GROUP BY `party_id`
#             ORDER BY `party_id`;
#         """)
#         records = self.cursor.fetchall()
#         return [Party(**i) for i in records]

#     def get_user_party(self,discord_id:int):
#         self.cursor.execute(f"SELECT `user_party`.discord_id,`party_data`.* FROM `stardb_user`.`user_party` LEFT JOIN `database`.`party_data` ON user_party.party_id = party_data.party_id WHERE `discord_id` = {discord_id}")
#         records = self.cursor.fetchall()
#         return [Party(**i) for i in records]

#     def get_party_data(self,party_id:int):
#         self.cursor.execute(f"SELECT * FROM `database`.`party_data` WHERE `party_id` = {party_id};")
#         records = self.cursor.fetchall()
#         if records:
#             return Party(**records[0])


class SQLRepository(
    UserRepository,
    CurrencyRepository,
    BetRepository,
    PetRepository,
    NotifyRepository,
    DynamicVoiceRepository,
    TicketRepository,
    RoleSaveRepository,
    WarningRepository,
    PollRepository,
    ElectionRepository,
    TwitchRepository,
    RPGRepository,
    TRPGRepository,
    BackupRepository,
    TokensRepository,
    CacheRepository,
    NetworkRepository,
    VIPRepository,
    GuildSettingRepository,
    MusicPlaylistRepository,
    WebsiteStatsRepository,
    PublicProfileRepository,
    RuntimeConfigRepository,
    TestRepository,
):
    """綜合SQL資料庫存取類別"""

    def init_cache(self):
        """全量初始化所有快取"""
        self.reload_cache()
        log.debug("SQLDB: cache init.")

    def reload_cache(self, *keys: DBCacheType) -> None:
        """重新載入指定快取（不傳參數時全量重載）"""
        targets = keys or tuple(DBCacheType)
        loaders: dict[DBCacheType, Callable] = {
            DBCacheType.VoiceLog: lambda: self.cache.voice_log.load(
                self.get_notify_channel_rawdict(NotifyChannelType.VoiceLog)
            ),
            DBCacheType.DynamicVoiceLobby: lambda: self.cache.dynamic_voice_lobby.load(
                self.get_all_dynamic_voice_lobby()
            ),
            DBCacheType.DynamicVoiceRoom: lambda: self.cache.dynamic_voice_room.load(self.get_all_dynamic_voice()),
            DBCacheType.TwitchCmd: lambda: self.cache.twitch_cmd.load(self.get_raw_chat_command_all()),
            DBCacheType.VoiceTimeCounter: lambda: self.cache.voice_time_counter.load(
                self.get_voice_time_counter_guilds()
            ),
        }
        for key in targets:
            if key in loaders:
                loaders[key]()
        log.debug("SQLDB: cache reloaded", extra={"targets": [k.value for k in targets]})

    def update_notify_channel(self, notify_type: NotifyChannelType):
        """更新通知頻道快取（全量重載指定類型）"""
        cache_type = DBCacheType.from_notify_channel(notify_type)
        if cache_type:
            self.cache.load(cache_type, self.get_notify_channel_rawdict(notify_type))

    def getif_dynamic_voice_room(self, channel_id: int):
        """取得動態語音房間"""
        return channel_id if channel_id in self.cache.dynamic_voice_room else None

    def get_twitch_cmd_response_cache(self, twitch_channel_id_input: int, command: str):
        """取得Twitch指令回應"""
        twitch_channel_id = int(twitch_channel_id_input)
        channel_cmds = self.cache.twitch_cmd.get(twitch_channel_id)
        return channel_cmds.get(command) if channel_cmds is not None else None

    def refresh_voice_time_counter_cache(self):
        """刷新語音時間計數器快取"""
        self.cache.voice_time_counter.load(self.get_voice_time_counter_guilds())


#: 每個位址的連線 timeout（秒）；重試的時間預算依它計算
CONNECT_TIMEOUT = 3


def create_sqldb(url: str | URL) -> SQLRepository:
    """連資料庫；非正式環境另外建 schema 與資料表。正式環境的結構只由 migration 建立，版本由 `runtime` 檢查。

    失敗時拋出例外，重試由呼叫端決定。
    """
    engine = create_engine(url, echo=False, pool_pre_ping=True, connect_args={"connect_timeout": CONNECT_TIMEOUT})
    try:
        if not is_production():
            schemas = {table.schema for table in SQLModel.metadata.tables.values() if table.schema}
            with engine.connect() as conn:
                for schema in schemas:
                    conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
                conn.commit()

            SQLModel.metadata.create_all(engine)
    except Exception:
        engine.dispose()
        raise

    session_factory = scoped_session(sessionmaker(bind=engine, class_=Session, autoflush=True, expire_on_commit=True))
    log.info(
        "SQL connect: online",
        extra={
            "dialect": engine.dialect.name,
            "version": engine.dialect.server_version_info,
            "db_user": engine.name,
            "db_host": engine.url.host,
        },
    )
    return SQLRepository(engine, session_factory)
