"""karpathy — personal living AI agent system."""
__version__ = "0.0.1"

# Auto-load ~/karpathy/.env so subprocess CLIs + adapters see API keys
# without each entrypoint having to call load_dotenv() itself.
import os as _os
from pathlib import Path as _Path
try:
    from dotenv import load_dotenv as _load_dotenv
    _env = _Path(__file__).resolve().parent.parent / ".env"
    if _env.exists():
        _load_dotenv(_env, override=False)
except ImportError:
    pass
