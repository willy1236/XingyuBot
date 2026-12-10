"""提案 embed 上的自訂文字預覽。"""


def preview(text: str, limit: int) -> str:
    """壓成單行並截短。換行保留的話，自訂文字可以偽造提案上的其他行誤導確認的人。"""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[:limit] + "…"
