# Repo-root conftest. Its mere presence puts the repo root on sys.path, so the
# suite under tests/ can import top-level modules (watcher, trade_bot, ...) after
# the move out of the root directory.

# Keep test output out of the production log: route the shared logger's file
# handler to logs/steam_trading_tests_<date>.log for the whole session (tests
# simulate tip failures / 429s that would otherwise look real in the bot's log).
from logger import logger as _logger

_logger.set_logfile_suffix_safe("tests")
