"""AgentAction discriminated union — the only actions the admin agent can emit.

Save / delete / confirm types are deliberately absent. The union itself is the
enforcement surface: the model cannot produce a type that isn't in it.
"""

from typing import Any, Literal

from pydantic import BaseModel


class NavigateTo(BaseModel):
    action_type: Literal["navigate_to"] = "navigate_to"
    route: str


class HighlightElement(BaseModel):
    action_type: Literal["highlight_element"] = "highlight_element"
    selector: str


class OpenDrawer(BaseModel):
    action_type: Literal["open_drawer"] = "open_drawer"
    drawer_id: str


class PrefillField(BaseModel):
    action_type: Literal["prefill_field"] = "prefill_field"
    field_id: str
    value: Any


class FocusElement(BaseModel):
    action_type: Literal["focus_element"] = "focus_element"
    selector: str


class PrefillApiOperations(BaseModel):
    action_type: Literal["prefill_api_operations"] = "prefill_api_operations"
    operations: list[dict[str, Any]]


AgentAction = (
    NavigateTo | HighlightElement | OpenDrawer | PrefillField | FocusElement | PrefillApiOperations
)
