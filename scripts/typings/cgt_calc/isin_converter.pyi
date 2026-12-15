from pathlib import Path
from .currency_converter import Session

class IsinConverter:
    session: Session
    def __init__(self, isin_translation_file: Path | None = None) -> None: ...
