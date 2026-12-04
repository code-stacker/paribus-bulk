from typing import Any, Dict, List

class CsvValidationError(Exception):
    def __init__(self, errors: List[Dict[str, Any]], total_rows: int = 0):
        super().__init__("CSV validation failed")
        self.errors = errors
        self.total_rows = total_rows