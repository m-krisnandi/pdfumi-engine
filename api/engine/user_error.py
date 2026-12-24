"""Tells the API why a file cannot be processed, in words meant for the user."""
import json
import sys

EXIT_CODE = 65
PREFIX = "USER_ERROR: "


class UserError(Exception):
    """The website has its own text for each code. The numbers are the ones that text needs."""

    def __init__(self, code, message, **numbers):
        super().__init__(message)
        self.code = code
        self.numbers = numbers


def run(main):
    """Run a script and report a UserError with its own exit code."""
    try:
        main()
    except UserError as error:
        print(PREFIX + json.dumps({"code": error.code, "message": str(error), **error.numbers}))
        sys.exit(EXIT_CODE)
