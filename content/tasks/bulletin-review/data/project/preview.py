import json
import logging
from pathlib import Path

from status import public_fields

logging.basicConfig(level=logging.INFO)
ticket = json.loads(Path("data/ticket.json").read_text())
print(json.dumps(public_fields(ticket), ensure_ascii=False))
