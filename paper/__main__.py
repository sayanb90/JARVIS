import sys

from trading.monitor import main

sys.exit(main(sys.argv[1:], prog="python -m paper"))
