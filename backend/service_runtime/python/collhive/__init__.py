"""CollHive's service runtime for Python (context API v2).

from collhive import tool, ToolError

@tool(read_only=True)
def search(context, query: str, limit: int = 10):
    '''Search the archive.

    Args:
        query: What to look for.
        limit: How many hits at most.
    '''

A file the employee attached (or one delivered earlier) reaches a tool as an
``<attachment:N>`` token in a string parameter; ``Attachment`` marks it:

    from collhive import tool, Attachment

    @tool
    def upload(context, file: Attachment, folder: str):
        '''Upload a file.'''
        data = context.read_file(file)
        context.send_file("receipt.txt", b"uploaded " + str(len(data)).encode())

A password or a one-time code the employee types for the model to hand to the tool (the model never
sees it) arrives in a ``Secret`` parameter as the real value (context API 7):

    from collhive import tool, Secret

    @tool
    def sign_in(context, username: str, password: Secret):
        origin = context.secret_origin("password")   # the site it was asked for, or None
        ...  # the tool, not CollHive, checks the value is used at that origin

A service with a data folder may also declare ONE function CollHive calls when an employee is
deleted, so it can remove that employee's data (it is not a tool; the model never sees it):

    from collhive import forget_user

    @forget_user
    def forget(context, user_id: str) -> None:
        ...  # idempotent: it may run more than once
"""

from collhive._tool import (
    CONTEXT_API,
    Attachment,
    CredentialRejected,
    Secret,
    ToolError,
    forget_user,
    tool,
)

__all__ = [
    "CONTEXT_API",
    "Attachment",
    "CredentialRejected",
    "Secret",
    "ToolError",
    "forget_user",
    "tool",
]
