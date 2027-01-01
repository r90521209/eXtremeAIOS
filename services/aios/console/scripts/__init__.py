"""Case scripts of the demo script mode (XAIOS-316). Each module adds the cases of one process to ``SCRIPTS``."""

from aios.console.scripts.o2c import O2C_SCRIPTS
from aios.console.scripts.p2p import P2P_SCRIPTS

SCRIPTS = {**O2C_SCRIPTS, **P2P_SCRIPTS}

__all__ = ["SCRIPTS"]
