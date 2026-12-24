import sys

if "--background" in sys.argv[1:]:
    # The background new-mail check runs all day: it does without GTK.
    from .background import main
    sys.exit(main())

from .app import main  # noqa: E402

sys.exit(main())
