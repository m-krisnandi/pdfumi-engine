"""Tells the API why a file cannot be processed, in words meant for the user."""
import sys

EXIT_CODE = 65
PREFIX = "USER_ERROR: "


class UserError(Exception):
    pass


def run(main):
    """Run a script and report a UserError with its own exit code."""
    try:
        main()
    except UserError as error:
        print(PREFIX + str(error))
        sys.exit(EXIT_CODE)
