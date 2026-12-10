from datetime import datetime
from typing import ClassVar

import discord
from pydantic import AliasPath, BaseModel, ConfigDict, Field, model_validator

from starlib.base.types import LocalDateTime
from starlib.database.postgresql.enums import McsmInstanceStatus, McssServerStatues
from starlib.utils import BotEmbed
from starlib.utils.time import convert_tz, nowtz

weather_warning_emojis = {
    "大雨特報": "🌧️",
    "解除大雨特報": "🌧️",
    "颱風警報": "🌀",
    "海上陸上颱風警報": "🌀",
    "海上颱風警報": "🌀",
    "解除颱風警報": "🌀",
    "濃霧特報": "🌫️",
    "解除濃霧特報": "🌫️",
    "豪雨特報": "⛈️",
    "解除豪雨特報": "⛈️",
    "陸上強風特報": "💨",
    "解除陸上強風特報": "💨",
}


class EarthquakeReport(BaseModel):
    """地震報告"""

    model_config = ConfigDict(extra="ignore")

    earthquakeNo: str = Field(validation_alias=AliasPath("EarthquakeNo"), strict=False)
    reportImageURI: str = Field(validation_alias=AliasPath("ReportImageURI"))
    web: str = Field(validation_alias=AliasPath("Web"))
    originTime: datetime = Field(validation_alias=AliasPath("EarthquakeInfo", "OriginTime"))
    depth: float = Field(validation_alias=AliasPath("EarthquakeInfo", "FocalDepth"))
    location: str = Field(validation_alias=AliasPath("EarthquakeInfo", "Epicenter", "Location"))
    magnitude: float = Field(validation_alias=AliasPath("EarthquakeInfo", "EarthquakeMagnitude", "MagnitudeValue"))
    reportColor: str = Field(validation_alias=AliasPath("ReportColor"))
    reportContent: str = Field(validation_alias=AliasPath("ReportContent"))
    intensity: dict = Field(validation_alias=AliasPath("intensity_dict"))

    @model_validator(mode="before")
    @classmethod
    def extract_intensity_info(cls, data: dict):
        data["EarthquakeNo"] = str(data["EarthquakeNo"])
        dct = {}
        for d in data["Intensity"]["ShakingArea"]:
            if d["AreaDesc"].startswith("最大震度"):
                dct[d["AreaDesc"]] = d["CountyName"]
        data["intensity_dict"] = dct
        return data

    @model_validator(mode="after")
    def __post_init__(self):
        self.originTime = convert_tz(self.originTime)
        return self

    @property
    def is_significant(self):
        return self.earthquakeNo[3:] != "000"

    def embed(self):
        match self.reportColor:
            case "綠色":
                color = 0x00BB00
            case "橙色":
                color = 0xF75000
            case "黃色":
                color = 0xFFFF37
            case _:
                color = 0xEA0000

        embed = discord.Embed(title="地震報告", description=self.reportContent, color=color, url=self.web)

        if self.is_significant:
            embed.add_field(name="地震編號", value=f"{self.earthquakeNo}")
        else:
            embed.add_field(name="地震編號", value=f"{self.earthquakeNo}（小規模）")
        embed.add_field(name="發生時間", value=self.originTime.strftime("%Y/%m/%d %H:%M:%S"))
        embed.add_field(name="震源深度", value=f"{self.depth} km")
        embed.add_field(name="芮氏規模", value=f"{self.magnitude}")
        embed.add_field(name="震央", value=self.location, inline=False)
        if self.intensity and self.earthquakeNo[3:] != "000":
            for key, value in sorted(self.intensity.items(), key=lambda x: x[0], reverse=True):
                embed.add_field(name=key, value=value, inline=False)
        embed.set_image(url=self.reportImageURI)
        embed.set_footer(text="中央氣象暑")
        embed.timestamp = self.originTime
        return embed


class Covid19Report:
    def __init__(self, data):
        self.time = data["time"]
        self.total = data["total"]
        self.new = data["new"]
        self.local = data["local"]
        self.outside = data["outside"]
        self.dead = data["dead"]

    def desplay(self):
        embed = BotEmbed.simple("台灣COVUD-19疫情")
        embed.add_field(name="新增確診", value=self.new)
        embed.add_field(name="本土病例", value=self.local)
        embed.add_field(name="境外移入", value=self.outside)
        embed.add_field(name="總確診數", value=self.total)
        embed.add_field(name="新增死亡", value=self.dead)
        embed.set_footer(text=self.time)
        return embed


class Forecast:
    def __init__(self, data):
        self.forecast_all = []
        self.timestart = None
        self.timeend = None
        for pos in data["records"]["location"]:
            # CWA 偶爾會回傳缺少部分天氣要素的縣市，依 elementName 取值，缺資料就略過該縣市
            elements = {e["elementName"]: e["time"] for e in pos["weatherElement"] if e.get("time")}
            if not all(key in elements for key in ("Wx", "MinT", "CI", "MaxT")):
                continue

            forecast_one = {
                "name": pos["locationName"],
                "Wx": elements["Wx"][0]["parameter"]["parameterName"],
                "minT": elements["MinT"][0]["parameter"]["parameterName"],
                "Cl": elements["CI"][0]["parameter"]["parameterName"],
                "maxT": elements["MaxT"][0]["parameter"]["parameterName"],
            }
            self.forecast_all.append(forecast_one)
            if self.timestart is None:
                self.timestart = elements["MaxT"][0]["startTime"]
                self.timeend = elements["MaxT"][0]["endTime"]

    def embed(self):
        embed = BotEmbed.general("天氣預報")
        for data in self.forecast_all:
            text = f"{data['Wx']}\n高低溫:{data['maxT']}/{data['minT']}\n{data['Cl']}"
            embed.add_field(name=data["name"], value=text)
        embed.timestamp = datetime.now()
        embed.set_footer(text=f"{self.timestart}至{self.timeend}")
        return embed


class Coordinate(BaseModel):
    CoordinateName: str
    CoordinateFormat: str
    StationLatitude: float
    StationLongitude: float


class ObsTime(BaseModel):
    DateTime: datetime


class GeoInfo(BaseModel):
    Coordinates: list[Coordinate]
    StationAltitude: str
    CountyName: str
    TownName: str
    CountyCode: str
    TownCode: str


class GustInfo(BaseModel):
    PeakGustSpeed: float
    Occurred_at: dict | None


class TemperatureInfo(BaseModel):
    AirTemperature: float | None = None
    Occurred_at: ObsTime | None = None


class DailyExtreme(BaseModel):
    DailyHigh: TemperatureInfo
    DailyLow: TemperatureInfo


class WeatherElement(BaseModel):
    Weather: str
    Now: dict
    WindDirection: int
    WindSpeed: float
    AirTemperature: float
    RelativeHumidity: int
    AirPressure: float
    GustInfo: GustInfo
    DailyExtreme: DailyExtreme


class WeatherReport(BaseModel):
    """自動氣象站氣象觀測資料"""

    StationName: str
    StationId: str
    ObsTime: ObsTime
    GeoInfo: GeoInfo
    WeatherElement: WeatherElement


class AffectedArea(BaseModel):
    locationName: str


class Locations(BaseModel):
    location: list[AffectedArea]


class HazardInfo(BaseModel):
    language: str
    phenomena: str
    significance: str
    affectedAreas: Locations


class Hazard(BaseModel):
    info: HazardInfo


class Hazards(BaseModel):
    hazard: list[Hazard]


class HazardConditions(BaseModel):
    hazards: Hazards


class Content(BaseModel):
    contentLanguage: str
    contentText: str


class Contents(BaseModel):
    content: Content


class ValidTime(BaseModel):
    startTime: datetime
    endTime: datetime


class DatasetInfo(BaseModel):
    datasetDescription: str
    datasetLanguage: str
    validTime: ValidTime
    issueTime: LocalDateTime
    update: datetime


class WeatherWarningReport(BaseModel):
    """天氣特報-各別天氣警特報之內容及所影響之區域"""

    datasetInfo: DatasetInfo
    contents: Contents
    hazardConditions: HazardConditions | None = None

    @model_validator(mode="after")
    def __post_init__(self):
        self.datasetInfo.issueTime = convert_tz(self.datasetInfo.issueTime)
        self.datasetInfo.validTime.startTime = convert_tz(self.datasetInfo.validTime.startTime)
        self.datasetInfo.validTime.endTime = convert_tz(self.datasetInfo.validTime.endTime)
        self.datasetInfo.update = convert_tz(self.datasetInfo.update)
        return self

    def embed(self):
        emoji = weather_warning_emojis.get(self.datasetInfo.datasetDescription, "🚨")
        embed = BotEmbed.general(
            "天氣警特報",
            title=f"{emoji}{self.datasetInfo.datasetDescription}",
            description=f"**{self.contents.content.contentText[1:]}**",
        )
        embed.add_field(name="發布時間", value=self.datasetInfo.issueTime.strftime("%Y/%m/%d %H:%M"))
        embed.add_field(name="開始時間", value=self.datasetInfo.validTime.startTime.strftime("%Y/%m/%d %H:%M"))
        embed.add_field(name="結束時間", value=self.datasetInfo.validTime.endTime.strftime("%Y/%m/%d %H:%M"))
        if self.hazardConditions:
            embed.add_field(
                name="涵蓋區域市",
                value=", ".join(
                    [i.locationName for i in self.hazardConditions.hazards.hazard[0].info.affectedAreas.location]
                ),
            )

        embed.timestamp = nowtz()
        embed.set_footer(text="中央氣象暑")
        return embed


class TyphoonWarningAuthor(BaseModel):
    name: str


class TyphoonWarningLink(BaseModel):
    rel: str
    href: str
    type: str


class TyphoonWarningTag(BaseModel):
    term: str
    scheme: str | None = None
    label: str | None = None


class TyphoonWarningTitleDetail(BaseModel):
    type: str
    language: str | None = None
    base: str
    value: str


class TyphoonWarningSummaryDetail(BaseModel):
    type: str
    language: str | None = None
    base: str
    value: str


class TyphoonWarningReport(BaseModel):
    id: str
    guidislink: bool
    link: str
    title: str
    title_detail: TyphoonWarningTitleDetail
    updated: datetime
    updated_parsed: list[int]
    authors: list[TyphoonWarningAuthor]
    author_detail: TyphoonWarningAuthor
    author: str
    links: list[TyphoonWarningLink]
    summary: str
    summary_detail: TyphoonWarningSummaryDetail
    tags: list[TyphoonWarningTag]

    def embed(self):
        embed = BotEmbed.general("颱風警報", title=self.title, description=self.summary.replace("＊", "\n- "))
        embed.add_field(name="發布時間", value=self.updated.strftime("%Y/%m/%d %H:%M"))
        embed.timestamp = self.updated
        embed.set_footer(text="NCDR")
        return embed


mcss_server_status = {
    0: "離線",
    1: "啟動",
    2: "停止",
}


class McssServer(BaseModel):
    """MCSS 伺服器設定模型"""

    server_id: str = Field(alias="serverId")
    status: McssServerStatues
    name: str
    description: str
    path_to_folder: str = Field(alias="pathToFolder")
    folder_name: str = Field(alias="folderName")
    type: str
    creation_date: datetime = Field(alias="creationDate")
    is_set_to_auto_start: bool = Field(alias="isSetToAutoStart")
    force_save_on_stop: bool = Field(alias="forceSaveOnStop")
    keep_online: int = Field(alias="keepOnline")
    java_allocated_memory: int = Field(alias="javaAllocatedMemory")
    java_startup_line: str = Field(alias="javaStartupLine")

    def embed(self):
        embed = BotEmbed.simple(self.name, self.description)
        embed.add_field(name="Minecraft類型", value=self.type)
        embed.add_field(name="伺服器狀態", value=f"{self.status.value}（{str(self.status)}）")
        embed.add_field(name="創建日期", value=self.creation_date.strftime("%Y-%m-%d %H:%M:%S"))
        embed.add_field(name="記憶體分配", value=f"{self.java_allocated_memory} MB")
        embed.set_footer(text=f"伺服器ID：{self.server_id}")
        return embed

    @property
    def port(self):
        parts = self.name.split()
        if self.description is not None:
            parts += self.description.split()
        for part in parts:
            if part.isdigit():
                num = int(part)
                if 25565 <= num <= 65535:
                    return num
        return None


class McsmDockerConfig(BaseModel):
    """對應 MCSManager `InstanceConfig.docker` 的 DockerConfig 型別"""

    containerName: str
    image: str
    memory: int
    ports: list[str]
    extraVolumes: list
    maxSpace: int | None = None
    network: int | None = None
    io: int | None = None
    networkMode: str
    networkAliases: list
    cpusetCpus: str
    cpuUsage: int
    workingDir: str
    changeWorkdir: bool
    env: list


class McsmTerminalOption(BaseModel):
    haveColor: bool
    pty: bool


class McsmEventTask(BaseModel):
    autoStart: bool
    autoRestart: bool
    # MCSM 舊設定沒有這個值時存成 null，寫成 int 會讓 get_server_detail 驗證失敗、連面板一起壞掉；None 視同 -1（不限）
    autoRestartMaxTimes: int | None = -1
    ignore: bool


class McsmPingConfig(BaseModel):
    ip: str
    port: int
    type: int


class McsmInstanceConfig(BaseModel):
    """對應 MCSManager 官方文件的 InstanceConfig 型別"""

    nickname: str
    startCommand: str
    stopCommand: str
    cwd: str
    ie: str
    oe: str
    createDatetime: int
    lastDatetime: int
    type: str
    tag: list
    endTime: int
    fileCode: str
    processType: str
    updateCommand: str
    actionCommandList: list
    crlf: int
    docker: McsmDockerConfig
    enableRcon: bool
    rconPassword: str
    rconPort: int
    rconIp: str
    terminalOption: McsmTerminalOption
    eventTask: McsmEventTask
    pingConfig: McsmPingConfig


class McsmInstanceInfo(BaseModel):
    currentPlayers: int
    fileLock: int
    maxPlayers: int
    openFrpStatus: bool
    playersChart: list
    version: str
    mcPingOnline: bool = False
    latency: float = 0
    allocatedPorts: list = []


class McsmProcessInfo(BaseModel):
    cpu: float
    memory: int
    ppid: int
    pid: int
    ctime: float
    elapsed: float
    timestamp: float


#: 節點沒有回應時，MCSM 在 advanced 清單裡放的佔位項目名稱（狀態為 Busy）
MCSM_PLACEHOLDER_NAME = "-- Unknown --"


class McsmServerSummary(BaseModel):
    """`GET /api/auth?advanced=true` 回傳的 instance 清單項目。"""

    server_id: str = Field(alias="instanceUuid")
    daemon_id: str = Field(alias="daemonId")
    nickname: str
    status: McsmInstanceStatus

    @property
    def name(self) -> str:
        return self.nickname


class McsmInstance(BaseModel):
    """對應 MCSManager 官方文件的 InstanceDetail 型別（`GET /api/instance`）

    `daemon_id` 不是 InstanceDetail 的一部分（呼叫端已知道自己打的是哪個節點），
    由 McsManagerAPI 在建立此物件前手動塞入。
    """

    type_dict: ClassVar[dict[str, str]] = {
        "minecraft/java": "原版（vanilla）",
        "minecraft/java/forge": "Forge",
        "minecraft/java/fabric": "Fabric",
        "minecraft/java/paper": "Paper",
    }

    server_id: str = Field(alias="instanceUuid")
    daemon_id: str = Field(alias="daemonId")
    config: McsmInstanceConfig
    info: McsmInstanceInfo
    # 文件上寫 InstanceDetail[] 也是列表端點（GET service/remote_service_instances）的回應型別，
    # 但實測列表端點回應不含 processInfo/space，只有單筆詳細查詢（GET instance）才有，故設為可選。
    process_info: McsmProcessInfo | None = Field(default=None, alias="processInfo")
    space: int | None = None
    started: int
    status: McsmInstanceStatus

    @property
    def name(self) -> str:
        return self.config.nickname

    @property
    def port(self) -> int | None:
        # 優先使用 tag 手動指定的連接埠，格式為 "port:15637"
        for tag in self.config.tag:
            if isinstance(tag, str) and tag.lower().startswith("port:"):
                value = tag.split(":", 1)[1].strip()
                if value.isdigit():
                    return int(value)
        # pingConfig 只用於 Minecraft ping，非 MC instance 也會留著預設的 25565，不能當作實際連接埠
        if self.config.type.startswith("minecraft"):
            return self.config.pingConfig.port
        # docker.ports 格式為 "主機埠:容器埠/協定"，取第一個主機埠
        if self.config.processType == "docker" and self.config.docker.ports:
            host_port = self.config.docker.ports[0].split(":")[0]
            if host_port.isdigit():
                return int(host_port)
        return None

    def embed(self):
        embed = BotEmbed.simple(self.name)
        embed.add_field(name="伺服器狀態", value=f"{self.status.value}（{str(self.status)}）")
        embed.add_field(name="連接埠", value=str(self.port) if self.port else "未知")
        embed.add_field(name="在線玩家", value=f"{self.info.currentPlayers}/{self.info.maxPlayers}")
        if self.info.mcPingOnline:
            embed.add_field(name="Minecraft版本", value=self.info.version or "未知")
        embed.add_field(name="類型", value=self.type_dict.get(self.config.type, self.config.type))
        embed.add_field(
            name="上次啟動時間",
            value=datetime.fromtimestamp(self.config.lastDatetime / 1000.0).astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        )
        embed.set_footer(
            text=f"建立於 {datetime.fromtimestamp(self.config.createDatetime / 1000.0).astimezone().strftime('%Y-%m-%d %H:%M:%S')}"
        )
        return embed
