import sys

if len(sys.argv) > 1 and sys.argv[1] == "strategies":
    from trading.registry import main as registry_main
    sys.exit(registry_main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] in ("status", "digest"):
    from trading.monitor import main as monitor_main
    sys.exit(monitor_main(sys.argv[1:]))

if len(sys.argv) > 1 and sys.argv[1] == "parity":
    from trading.parity import main as parity_main
    sys.exit(parity_main(sys.argv[2:]))

from trading.paper import main  # noqa: E402

sys.exit(main())
