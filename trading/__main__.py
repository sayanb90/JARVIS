import sys

if len(sys.argv) > 1 and sys.argv[1] == "strategies":
    from trading.registry import main as registry_main
    sys.exit(registry_main(sys.argv[2:]))

from trading.paper import main  # noqa: E402

sys.exit(main())
