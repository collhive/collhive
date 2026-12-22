"""Sandbox runners: the admin API's request and response models.

A **runner** is a machine that runs environments and services in containers. These schemas are
serialised to OpenAPI / TypeScript by the codegen pipeline - never hand-edit the generated output.
The token is write-only: no response carries it, only ``has_token``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from backend.constants import (
    SANDBOX_RUNNER_NAME_MAX_LENGTH,
    SANDBOX_RUNNER_TLS_CA_MAX_BYTES,
    SANDBOX_RUNNER_TOKEN_MAX_BYTES,
    SANDBOX_RUNNER_URL_MAX_LENGTH,
)


class SandboxRunnerGpuHolder(BaseModel):
    """The environment whose sandbox holds a GPU (as the last health check saw it)."""

    environment_id: UUID | None = None
    environment_name: str | None = None


class SandboxRunnerGpu(BaseModel):
    """One GPU a runner reported."""

    id: str
    vendor: Literal["nvidia", "amd", "intel"]
    model: str
    memory_mib: int | None = None
    # None: free.
    in_use_by: SandboxRunnerGpuHolder | None = None


class SandboxRunnerCreate(BaseModel):
    """A new runner. Its token is set separately (``PUT .../{id}/token``, write-only)."""

    model_config = ConfigDict(extra="forbid")

    display_name: str = Field(max_length=SANDBOX_RUNNER_NAME_MAX_LENGTH * 4)
    base_url: str = Field(max_length=SANDBOX_RUNNER_URL_MAX_LENGTH * 2)
    # The PEM text of a private certificate authority the runner's certificate is signed by.
    tls_ca: str | None = Field(default=None, max_length=SANDBOX_RUNNER_TLS_CA_MAX_BYTES * 2)
    enabled: bool = True
    # This runner host is kept for GPU sandboxes (a sandbox escape through the GPU
    # driver lands on it). Only a dedicated runner runs GPU sandboxes. Off by default.
    dedicated: bool = False
    # The sandbox size: what a record that asks for nothing gets, and the
    # most a record on this runner may ask for. Memory and work space in MiB. Left out: today's
    # size (1 CPU, 2048 MiB, 1024 MiB of work space). Checked by the service, which answers a
    # structured refusal naming the numbers.
    default_cpus: int | None = None
    default_memory_mib: int | None = None
    default_work_mib: int | None = None
    max_cpus: int | None = None
    max_memory_mib: int | None = None
    max_work_mib: int | None = None


class SandboxRunnerPatch(BaseModel):
    """Only the fields sent change. ``tls_ca`` sent as null clears the CA (the system trust store
    applies again); a null name, address or switch is "unchanged"."""

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(default=None, max_length=SANDBOX_RUNNER_NAME_MAX_LENGTH * 4)
    base_url: str | None = Field(default=None, max_length=SANDBOX_RUNNER_URL_MAX_LENGTH * 2)
    tls_ca: str | None = Field(default=None, max_length=SANDBOX_RUNNER_TLS_CA_MAX_BYTES * 2)
    enabled: bool | None = None
    # Dedicate the runner to GPU sandboxes, or clear it (refused while environments
    # on it ask for a GPU). A null is "unchanged".
    dedicated: bool | None = None
    # The sandbox size, MiB for memory and work space. A null is
    # "unchanged". Checked by the service, which answers a structured refusal naming the numbers.
    default_cpus: int | None = None
    default_memory_mib: int | None = None
    default_work_mib: int | None = None
    max_cpus: int | None = None
    max_memory_mib: int | None = None
    max_work_mib: int | None = None


class SandboxRunnerTokenSet(BaseModel):
    """The access token the runner expects (its own ``SANDBOX_RUNNER_TOKEN``). Write-only."""

    model_config = ConfigDict(extra="forbid")

    token: SecretStr = Field(max_length=SANDBOX_RUNNER_TOKEN_MAX_BYTES * 2)


class SandboxRunnerInUse(BaseModel):
    """What uses a runner right now: the records that chose it (the default's count includes
    every record that follows it) and the live sandboxes recorded on it."""

    environments: int
    services: int
    live_sessions: int
    live_containers: int


class SandboxRunnerResponse(BaseModel):
    id: UUID
    display_name: str
    base_url: str
    # The token itself is never returned.
    has_token: bool
    # The CA is a public certificate: returned, so the form can show and edit it.
    tls_ca: str | None = None
    enabled: bool
    is_default: bool
    # The last health check (None until the first one).
    checked_at: datetime | None = None
    check_ok: bool | None = None
    check_error: str | None = None
    # The runner's own ``SANDBOX_RUNNER_ID`` as it reported it.
    reported_runner_id: str | None = None
    # The sandbox size. Memory and work space in MiB.
    default_cpus: int
    default_memory_mib: int
    default_work_mib: int
    max_cpus: int
    max_memory_mib: int
    max_work_mib: int
    # The Docker host's capacity as the last health check reported it (None until then, or from
    # a runner that predates it): shown and warned about, never enforced.
    host_cpus: int | None = None
    host_memory_mib: int | None = None
    # The runner is kept for GPU sandboxes, and the GPUs its last good health check
    # reported (empty until then, and for a runner with none). A runner reporting GPUs that is
    # not dedicated never gets a GPU sandbox.
    dedicated: bool = False
    gpus: list[SandboxRunnerGpu] = []
    in_use: SandboxRunnerInUse
    created_at: datetime
    updated_at: datetime


class ImplicitSandboxRunner(BaseModel):
    """The in-process dev runner (``ENVIRONMENTS_ENABLED``), the implicit default while there is no
    runner row. Not a row: listed read-only, "Add a runner to replace it"."""

    display_name: str
    base_url: str


class SandboxRunnersResponse(BaseModel):
    runners: list[SandboxRunnerResponse]
    # Set only while the table is empty and the in-process runner is on.
    implicit_default: ImplicitSandboxRunner | None = None


class SandboxRunnerRef(BaseModel):
    """The runner a record runs on, as an environment's or a service's response carries it
    (``runner_id`` is the record's own choice, None = follow the default; this is where that
    resolves to). A record whose runner is down shows "Runner unreachable" from ``check_ok``."""

    # None for the implicit in-process dev runner.
    id: UUID | None = None
    display_name: str
    is_default: bool
    enabled: bool
    check_ok: bool | None = None
    check_error: str | None = None
    checked_at: datetime | None = None
    # The runner's sandbox size: what a record that asks for nothing gets
    # (the placeholders of the Size fields) and the most it may ask for. Memory and work space in
    # MiB. Today's size for the in-process dev runner.
    default_cpus: int = 1
    default_memory_mib: int = 2048
    default_work_mib: int = 1024
    max_cpus: int = 1
    max_memory_mib: int = 2048
    max_work_mib: int = 1024
    # Whether it runs GPU sandboxes, and the GPUs it last reported (the GPU select's
    # reasons: "Render box reports none", "not dedicated").
    dedicated: bool = False
    gpus: list[SandboxRunnerGpu] = []


class SandboxRunnerRefusal(BaseModel):
    """A refused runner request - the 422 ``detail``: ``{code, field, message, runner_id}``.
    ``runner_id`` is set on a ``size_exceeds_runner`` refusal: the runner whose maximum refused
    (absent for the in-process dev runner, which has no settings page)."""

    code: str
    field: str | None = None
    message: str
    runner_id: str | None = None


class SandboxRunnerRefusalResponse(BaseModel):
    detail: SandboxRunnerRefusal


class SandboxRunnerUseRecord(BaseModel):
    kind: Literal["environment", "service"]
    id: UUID
    display_name: str


class SandboxRunnerConflict(BaseModel):
    """A refused change of a runner in use or of the default - the 409 ``detail``.
    ``code``: ``display_name_taken`` | ``runner_in_use`` | ``runner_is_default`` |
    ``runner_too_small_for_records`` (a change that would leave records too small; ``records``
    names up to 10, each with its numbers in the message) | ``runner_needed_for_gpu`` (clearing
    a runner's dedicated flag, or making it the default, while environments ask for a GPU it
    would not give; ``records`` names them). For
    ``runner_in_use`` ``records`` names up to 10 of the records on it, ``more`` how many else,
    ``live_sessions`` the sandboxes recorded on it that are not released."""

    code: str
    message: str
    records: list[SandboxRunnerUseRecord] = []
    more: int = 0
    live_sessions: int = 0
    # Rows that still hold a sandbox or a build on the runner (live sessions and containers, a
    # replaced container not yet released, builds in flight), and whether only they hold it: then
    # a delete with ``force=true`` ends them as part of the delete (a runner that is gone for good).
    unreleased: int = 0
    can_force: bool = False


class SandboxRunnerConflictResponse(BaseModel):
    detail: SandboxRunnerConflict


SANDBOX_RUNNER_RESPONSES: dict[int | str, dict[str, object]] = {
    409: {"model": SandboxRunnerConflictResponse, "description": "The change conflicts."},
    422: {"model": SandboxRunnerRefusalResponse, "description": "The request was refused."},
}
