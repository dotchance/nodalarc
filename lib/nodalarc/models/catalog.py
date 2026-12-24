# Copyright 2024-2026 .chance (dotchance)
# SPDX-License-Identifier: AGPL-3.0-only
# Additional terms under AGPL-3.0 Section 7 are in the NOTICE file.
"""Typed catalog primitive models."""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    AnyUrl,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    WithJsonSchema,
    model_validator,
)

from nodalarc.catalog_refs import (
    BodyRef,
    NodeRef,
    OrbitRef,
    PayloadRef,
    ProfileRef,
    SiteRef,
    TerminalRef,
)
from nodalarc.model_validation import (
    AddressFamily,
    AwareTimestamp,
    EnvName,
    FiniteFloat,
    Identifier,
    MountPath,
    NonNegativeFiniteFloat,
    NonNegativeInteger,
    PinnedImage,
    PositiveFiniteFloat,
    PositiveInteger,
    RegistryHost,
    SegmentId,
    StrictBoolean,
    TerminalMedium,
)
from nodalarc.models.segments import (
    GroundScheduling,
    LagrangeFrame,
    OriginatedPrefixes,
    SegmentClock,
)
from nodalarc.tle import validate_tle_pair

_URL_ADAPTER = TypeAdapter(AnyUrl)


def _validate_url(value: str) -> str:
    _URL_ADAPTER.validate_python(value)
    return value


Url = Annotated[
    str,
    AfterValidator(_validate_url),
    WithJsonSchema({"type": "string", "format": "uri"}),
]

type MountRole = Literal["access", "isl", "crosslink", "backbone"]
type ForwardingClass = Literal["routed", "host", "bridge", "control_only"]
# "crtbp" (three-body NRHO/halo trajectories) is structurally valid grammar;
# the runtime-support layer rejects it with a typed UnsupportedFeature until a
# CR3BP propagator lands. Kepler elements cannot represent those orbits.
Propagator = Literal["two_body", "j2_mean_elements", "crtbp"]
type PhasingMode = Literal["walker_delta", "walker_star", "evenly_spaced_mean_anomaly"]


class _FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    @model_validator(mode="after")
    def _unique_tags(self) -> _FrozenModel:
        tags = getattr(self, "tags", None)
        if tags is not None and len(set(tags)) != len(tags):
            raise ValueError("tags must not contain duplicates")
        return self


class Body(_FrozenModel):
    """A planet or a moon."""

    id: Identifier = Field(
        description="Name of the body. The same as the file's name.",
    )
    display_name: str = Field(
        description="Name the page shows.",
    )
    gravitational_parameter_km3_s2: PositiveFiniteFloat = Field(
        description="How strongly the body attracts, in km³/s². It sets how fast satellites go around.",
    )
    mean_radius_km: PositiveFiniteFloat = Field(
        description="Average radius. NodalArc uses it for how far a high site sees below its horizon.",
    )
    equatorial_radius_km: PositiveFiniteFloat = Field(
        description="Radius at the equator. Orbit altitudes are counted from it.",
    )
    polar_radius_km: PositiveFiniteFloat = Field(
        description="Radius at the poles. Both radii together give the shape that blocks links.",
    )
    reference: Url = Field(
        description="Web address where the figures come from.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )


class DirectionalBandwidth(_FrozenModel):
    """How fast a terminal sends and receives, in Mbit/s."""

    transmit: PositiveFiniteFloat = Field(
        description="Rate at which the terminal sends.",
    )
    receive: PositiveFiniteFloat = Field(
        description="Rate at which the terminal receives.",
    )


class RfSignal(_FrozenModel):
    """Radio signal of a terminal. NodalArc keeps it as information and computes nothing from it."""

    model_config = ConfigDict(title="RF signal")

    band: Identifier = Field(
        description="Radio band, such as `ka` or `s`.",
    )
    frequency_hz: PositiveFiniteFloat = Field(
        description="Carrier frequency, in hertz.",
    )


class OpticalSignal(_FrozenModel):
    """Light a terminal uses. NodalArc keeps it as information and computes nothing from it."""

    model_config = ConfigDict(title="Optical signal")

    wavelength_nm: PositiveFiniteFloat = Field(
        description="Wavelength, in nanometres.",
    )


class AngleRange(_FrozenModel):
    """A range of angles, in degrees."""

    min: FiniteFloat = Field(
        description="Smallest angle.",
    )
    max: FiniteFloat = Field(
        description="Largest angle.",
    )

    @model_validator(mode="after")
    def _ordered(self) -> AngleRange:
        if self.max < self.min:
            raise ValueError("angle range max must be >= min")
        return self


class TerminalLimits(_FrozenModel):
    """Where a terminal can point, and how fast it can turn. NodalArc makes one angle of the two
    ranges: a cone around the direction the terminal faces, or a band around the satellite's
    horizontal for links between satellites."""

    azimuth_deg: AngleRange = Field(
        description=(
            "How far the terminal turns sideways. The wider of the two ranges is that angle, "
            "unless this one is a full circle."
        ),
    )
    elevation_deg: AngleRange = Field(
        description=(
            "How far the terminal tilts up and down. With a full circle sideways, the lowest "
            "angle decides."
        ),
    )
    max_tracking_rate_deg_s: PositiveFiniteFloat = Field(
        description="How fast the terminal can turn to follow a peer. Faster peers cannot be linked.",
    )


class LocalVerticalBoresight(_FrozenModel):
    """The terminal faces straight up from its site."""

    mode: Literal["local_vertical"] = Field(
        description="`local_vertical`: faces straight up.",
    )


class ConfiguredTopocentricBoresight(_FrozenModel):
    """The terminal faces one direction you state."""

    mode: Literal["configured_topocentric"] = Field(
        description="`configured_topocentric`: faces one direction.",
    )
    azimuth_deg: FiniteFloat = Field(
        description="Compass direction the terminal faces, in degrees from north through east.",
    )
    elevation_deg: FiniteFloat = Field(
        description="Angle above the horizon at which the terminal faces, in degrees.",
    )


class SteerableEnvelopeBoresight(_FrozenModel):
    """The terminal can face any direction inside a window of the sky."""

    mode: Literal["steerable_envelope"] = Field(
        description="`steerable_envelope`: faces anywhere inside a window.",
    )
    azimuth_deg: AngleRange = Field(
        description="Compass directions of the window, in degrees from north through east.",
    )
    elevation_deg: AngleRange = Field(
        description="Angles above the horizon of the window, in degrees.",
    )


Boresight = LocalVerticalBoresight | ConfiguredTopocentricBoresight | SteerableEnvelopeBoresight


class NadirBoresight(_FrozenModel):
    """A satellite's terminal faces the ground of the body whose stations it serves."""

    mode: Literal["nadir"] = Field(
        description="`nadir`: faces the ground.",
    )


class Terminal(_FrozenModel):
    """A radio or optical terminal, as a model that nodes can carry. It says what the hardware
    can do."""

    id: Identifier = Field(
        description="Name of the terminal. The same as the file's name.",
    )
    display_name: str = Field(
        description="Name the page shows.",
    )
    medium: TerminalMedium = Field(
        description="Radio (`rf`) or `optical`. Only terminals of one medium link to each other.",
    )
    signal: RfSignal | OpticalSignal = Field(
        description="Radio band and frequency, or wavelength.",
    )
    bandwidth_mbps: DirectionalBandwidth = Field(
        description="How fast the terminal sends and receives. Link speed follows from it.",
    )
    tracking_capacity: PositiveInteger = Field(
        description=(
            "How many peers one terminal follows at once. NodalArc refuses a session that links a "
            "terminal with more than 1."
        ),
    )
    max_range_km: PositiveFiniteFloat = Field(
        description="Farthest distance at which the terminal works.",
    )
    limits: TerminalLimits = Field(
        description="Where the terminal can point, and how fast it can turn.",
    )
    reference: Url = Field(
        description="Web address where the figures come from.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )

    @model_validator(mode="after")
    def _signal_matches_medium(self) -> Terminal:
        if self.medium == "rf" and not isinstance(self.signal, RfSignal):
            raise ValueError("rf terminal requires rf signal fields")
        if self.medium == "optical" and not isinstance(self.signal, OpticalSignal):
            raise ValueError("optical terminal requires optical signal fields")
        return self


class OrbitElements(_FrozenModel):
    """Size and shape of an orbit, as orbital elements."""

    semi_major_axis_km: PositiveFiniteFloat = Field(
        description="Half the longest diameter of the orbit.",
    )
    eccentricity: Annotated[FiniteFloat, Field(ge=0, lt=1)] = Field(
        description="How stretched the orbit is. 0 is a circle.",
    )


class CircularShape(_FrozenModel):
    """A circular orbit."""

    model_config = ConfigDict(title="Circular orbit")

    altitude_km: PositiveFiniteFloat = Field(
        description="Height above the equator's radius.",
    )


class PerigeeApogeeShape(_FrozenModel):
    """An orbit given by its lowest and highest points."""

    model_config = ConfigDict(title="Elliptical orbit")

    perigee_altitude_km: PositiveFiniteFloat = Field(
        description="Height of the lowest point, above the equator's radius.",
    )
    apogee_altitude_km: PositiveFiniteFloat = Field(
        description="Height of the highest point, above the equator's radius.",
    )

    @model_validator(mode="after")
    def _ordered(self) -> PerigeeApogeeShape:
        if self.apogee_altitude_km < self.perigee_altitude_km:
            raise ValueError("apogee_altitude_km must be >= perigee_altitude_km")
        return self


OrbitShape = CircularShape | PerigeeApogeeShape


class OrbitOrientation(_FrozenModel):
    """How an orbit lies in space."""

    inclination_deg: FiniteFloat = Field(
        description="Tilt against the equator. 0 is over the equator, 90 is over the poles.",
    )
    raan_deg: FiniteFloat = Field(
        description="Direction in which the orbit crosses the equator northward, in degrees.",
    )
    argument_of_perigee_deg: FiniteFloat = Field(
        description="Where the lowest point lies along the orbit, in degrees from the northward crossing.",
    )


class OrbitPhase(_FrozenModel):
    """Where a satellite is on its orbit at the epoch."""

    mean_anomaly_deg: FiniteFloat = Field(
        description="Position along the orbit at the epoch, in degrees from the lowest point.",
    )


class Orbit(_FrozenModel):
    """An orbit that satellites and constellations can use. State its size as `elements` or as
    `shape`."""

    id: Identifier = Field(
        description="Name of the orbit. The same as the file's name.",
    )
    central_body: BodyRef = Field(
        description="Body the orbit goes around.",
    )
    epoch: AwareTimestamp = Field(
        description="Time at which the position on the orbit holds.",
    )
    elements: OrbitElements | None = Field(
        default=None,
        description="Size and shape as orbital elements. Leave it out when you state `shape`.",
    )
    shape: OrbitShape | None = Field(
        default=None,
        description="Size and shape as altitudes. Leave it out when you state `elements`.",
    )
    orientation: OrbitOrientation = Field(
        description="How the orbit lies in space.",
    )
    phase: OrbitPhase = Field(
        description="Where the satellite is on the orbit at the epoch.",
    )
    propagator: Propagator = Field(
        description=(
            "How NodalArc moves the satellite. `two_body` keeps the orbit fixed, "
            "`j2_mean_elements` turns it as a flattened body does. `crtbp` is not supported yet."
        ),
    )
    reference: Url = Field(
        description="Web address where the figures come from.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )

    @model_validator(mode="after")
    def _exactly_one_form(self) -> Orbit:
        if (self.elements is None) == (self.shape is None):
            raise ValueError("orbit requires exactly one of elements or shape")
        return self


class Payload(_FrozenModel):
    """A computer a node carries, such as a DTN host. It says what the computer is and what it
    runs."""

    id: Identifier = Field(
        description="Name of the payload. The same as the file's name.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    forwarding: Literal["routed", "host"] = Field(
        description="`routed` forwards packets between networks. `host` only sends and receives its own.",
    )
    profile: ProfileRef = Field(
        description="Software the payload runs.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels for people who browse the catalog. A session cannot select by them.",
    )
    reference: Url | None = Field(
        default=None,
        description="Web address where the figures come from.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )


LinuxCapability = Literal[
    "AUDIT_WRITE",
    "CHOWN",
    "DAC_OVERRIDE",
    "FOWNER",
    "FSETID",
    "KILL",
    "MKNOD",
    "NET_ADMIN",
    "NET_BIND_SERVICE",
    "NET_RAW",
    "SETFCAP",
    "SETGID",
    "SETPCAP",
    "SETUID",
    "SYS_ADMIN",
    "SYS_CHROOT",
]
RootFilesystem = Literal["read_only", "ephemeral_writable"]

_ARGV_MAX_ELEMENTS = 64
_ARGV_MAX_TOTAL_BYTES = 4096


def _validate_argv(argv: tuple[str, ...], *, field: str) -> None:
    if not argv:
        raise ValueError(f"{field} must be a nonempty list")
    if any(not element or "\x00" in element for element in argv):
        raise ValueError(f"{field} elements must be nonempty and NUL-free")
    if len(argv) > _ARGV_MAX_ELEMENTS:
        raise ValueError(f"{field} exceeds {_ARGV_MAX_ELEMENTS} elements")
    if sum(len(element.encode()) for element in argv) > _ARGV_MAX_TOTAL_BYTES:
        raise ValueError(f"{field} exceeds {_ARGV_MAX_TOTAL_BYTES} bytes total")


def _validate_capabilities(capabilities: tuple[str, ...]) -> None:
    if list(capabilities) != sorted(set(capabilities)):
        raise ValueError("capabilities must be unique and in ascending order")


def _mount_paths_conflict(path_a: str, path_b: str) -> bool:
    return path_a == path_b or path_a.startswith(f"{path_b}/") or path_b.startswith(f"{path_a}/")


def _validate_mount_conflicts(paths: list[str], *, owner: str) -> None:
    for index, path in enumerate(paths):
        for other in paths[index + 1 :]:
            if _mount_paths_conflict(path, other):
                raise ValueError(f"{owner} mount destinations conflict: {path!r} and {other!r}")


class ProfileVolume(_FrozenModel):
    """Storage a container can write to. It is empty when the pod starts and gone when the pod
    ends."""

    name: Identifier = Field(
        description="Name that mounts refer to.",
    )
    kind: Literal["ephemeral"] = Field(
        description="Only `ephemeral` exists: storage that lasts as long as the pod.",
    )
    medium: Literal["memory", "node"] = Field(
        description="Where the data lives: in `memory`, or on the disk of the server (`node`).",
    )
    size_mi: PositiveInteger = Field(
        description="Most data it holds, in MiB.",
    )


class ProfileMount(_FrozenModel):
    """Puts a volume into a container."""

    volume: Identifier = Field(
        description="Name of the volume.",
    )
    path: MountPath = Field(
        description="Directory in the container where the volume appears.",
    )
    read_only: StrictBoolean = Field(
        default=False,
        description="Set it to true when the container must not write there.",
    )


class ProfileResourceAmounts(_FrozenModel):
    """An amount of processor time and memory."""

    cpu_m: PositiveInteger = Field(
        description="Processor time, in thousandths of a core. 500 is half a core.",
    )
    memory_mi: PositiveInteger = Field(
        description="Memory, in MiB.",
    )


class ProfileResources(_FrozenModel):
    """Processor time and memory a container gets."""

    requests: ProfileResourceAmounts = Field(
        description="What is set aside for the container. Kubernetes places pods by it.",
    )
    limits: ProfileResourceAmounts = Field(
        description="Most the container may use. It is not below the request.",
    )

    @model_validator(mode="after")
    def _limits_cover_requests(self) -> ProfileResources:
        if self.limits.cpu_m < self.requests.cpu_m:
            raise ValueError("cpu limit must be >= cpu request")
        if self.limits.memory_mi < self.requests.memory_mi:
            raise ValueError("memory limit must be >= memory request")
        return self


class EnvValueFrom(_FrozenModel):
    """An address of one node of the session. Exactly one node may carry the tag."""

    tag: Identifier = Field(
        description="Tag that this one node carries.",
    )
    interface: Identifier = Field(
        description="Interface of that node whose address you want.",
    )
    family: AddressFamily = Field(
        description="`ipv4` or `ipv6`.",
    )


class LiteralEnvEntry(_FrozenModel):
    """An environment variable with a value you write."""

    name: EnvName = Field(
        description="Name of the variable.",
    )
    value: str = Field(
        description="Value of the variable.",
    )


class ResolvedEnvEntry(_FrozenModel):
    """An environment variable that holds an address of a node in the session."""

    name: EnvName = Field(
        description="Name of the variable.",
    )
    value_from: EnvValueFrom = Field(
        description="Node and interface whose address becomes the value.",
    )


EnvEntry = LiteralEnvEntry | ResolvedEnvEntry


def _validate_env_names(entries: tuple[EnvEntry, ...], *, owner: str) -> None:
    names = [entry.name for entry in entries]
    if len(set(names)) != len(names):
        raise ValueError(f"{owner} env names must be unique")


class SshTerminalSurface(_FrozenModel):
    """Browser terminals reach the node through SSH. The image runs its own SSH server."""

    surface: Literal["ssh"] = Field(
        description="`ssh`: connect to the SSH server of the image.",
    )
    authorized_keys_path: MountPath = Field(
        description="Directory where NodalArc puts the public key of the session, as `authorized_keys`.",
    )


class ExecTerminalSurface(_FrozenModel):
    """Browser terminals start a command in the node's container."""

    surface: Literal["exec"] = Field(
        description="`exec`: start a command in the container.",
    )
    command: tuple[str, ...] = Field(
        description="Command to start, such as a shell.",
    )

    @model_validator(mode="after")
    def _argv_rules(self) -> ExecTerminalSurface:
        _validate_argv(self.command, field="terminal command")
        return self


ProfileTerminal = SshTerminalSurface | ExecTerminalSurface


class ProfileReadiness(_FrozenModel):
    """How NodalArc learns that a node works."""

    argv: tuple[str, ...] = Field(
        description=(
            "Command that NodalArc runs in the container. The node is ready once the command "
            "succeeds."
        ),
    )
    timeout_seconds: PositiveInteger = Field(
        description="Longest one try may take.",
    )
    period_seconds: PositiveInteger = Field(
        description="Time between two tries.",
    )

    @model_validator(mode="after")
    def _argv_rules(self) -> ProfileReadiness:
        _validate_argv(self.argv, field="readiness argv")
        return self


class ProfileSidecar(_FrozenModel):
    """Another container in the node's pod, beside the main one."""

    name: Identifier = Field(
        description="Name of the container.",
    )
    registry: RegistryHost | None = Field(
        default=None,
        description="Registry that holds the image. Without it, the profile's own registry is used.",
    )
    image: PinnedImage = Field(
        description="Image, pinned by its digest.",
    )
    command: tuple[str, ...] | None = Field(
        default=None,
        description="Replaces the image's own start command.",
    )
    args: tuple[str, ...] | None = Field(
        default=None,
        description="Arguments for the start command.",
    )
    env: tuple[EnvEntry, ...] = Field(
        default=(),
        description="Environment variables of the container.",
    )
    capabilities: tuple[LinuxCapability, ...] = Field(
        default=(),
        description="Linux capabilities the container needs. All others are removed.",
    )
    root_filesystem: RootFilesystem = Field(
        default="read_only",
        description="`read_only`, or `ephemeral_writable` when the software must write to its own files.",
    )
    resources: ProfileResources = Field(
        description="Processor time and memory of the container.",
    )
    mounts: tuple[ProfileMount, ...] = Field(
        default=(),
        description="Volumes the container uses.",
    )

    @model_validator(mode="after")
    def _sidecar_rules(self) -> ProfileSidecar:
        _validate_capabilities(self.capabilities)
        for field_name in ("command", "args"):
            argv = getattr(self, field_name)
            if argv is not None:
                _validate_argv(argv, field=f"sidecar {field_name}")
        _validate_env_names(self.env, owner=f"sidecar {self.name!r}")
        _validate_mount_conflicts(
            [mount.path for mount in self.mounts], owner=f"sidecar {self.name!r}"
        )
        return self


class Profile(_FrozenModel):
    """Everything a node runs: its image, its settings and its limits."""

    id: Identifier = Field(
        description="Name of the profile. The same as the file's name.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    adapter: Identifier | None = Field(
        default=None,
        description=(
            "Module that writes the node's configuration for this image, such as `frr`. Without "
            "it, NodalArc writes none."
        ),
    )
    registry: RegistryHost = Field(
        description="Registry that holds the image.",
    )
    image: PinnedImage = Field(
        description="Image, pinned by its digest.",
    )
    command: tuple[str, ...] | None = Field(
        default=None,
        description="Replaces the image's own start command.",
    )
    args: tuple[str, ...] | None = Field(
        default=None,
        description="Arguments for the start command.",
    )
    env: tuple[EnvEntry, ...] = Field(
        default=(),
        description="Environment variables of the container.",
    )
    capabilities: tuple[LinuxCapability, ...] = Field(
        default=(),
        description="Linux capabilities the container needs. All others are removed.",
    )
    root_filesystem: RootFilesystem = Field(
        default="read_only",
        description="`read_only`, or `ephemeral_writable` when the software must write to its own files.",
    )
    config_mount: MountPath | None = Field(
        default=None,
        description="Directory where the files the adapter writes appear. It needs an adapter.",
    )
    volumes: tuple[ProfileVolume, ...] = Field(
        default=(),
        description="Storage the containers can write to.",
    )
    mounts: tuple[ProfileMount, ...] = Field(
        default=(),
        description="Volumes the main container uses.",
    )
    resources: ProfileResources = Field(
        description="Processor time and memory of the main container.",
    )
    readiness: ProfileReadiness | None = Field(
        default=None,
        description="How NodalArc learns that the node works.",
    )
    terminal: ProfileTerminal | None = Field(
        default=None,
        description="How a browser terminal reaches the node. Without it, the node has none.",
    )
    sidecars: tuple[ProfileSidecar, ...] = Field(
        default=(),
        description="Further containers in the same pod.",
    )
    reference: Url | None = Field(
        default=None,
        description="Web address where the figures come from.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )

    @model_validator(mode="after")
    def _profile_rules(self) -> Profile:
        _validate_capabilities(self.capabilities)
        for field_name in ("command", "args"):
            argv = getattr(self, field_name)
            if argv is not None:
                _validate_argv(argv, field=field_name)
        _validate_env_names(self.env, owner="profile")

        if self.config_mount is not None and self.adapter is None:
            raise ValueError("config_mount requires an adapter")

        volume_names = [volume.name for volume in self.volumes]
        if len(set(volume_names)) != len(volume_names):
            raise ValueError("profile volume names must be unique")
        declared_volumes = set(volume_names)
        for mount in self.mounts:
            if mount.volume not in declared_volumes:
                raise ValueError(f"profile mounts undeclared volume {mount.volume!r}")
        for sidecar in self.sidecars:
            for mount in sidecar.mounts:
                if mount.volume not in declared_volumes:
                    raise ValueError(
                        f"sidecar {sidecar.name!r} mounts undeclared volume {mount.volume!r}"
                    )

        primary_paths = [mount.path for mount in self.mounts]
        if self.config_mount is not None:
            primary_paths.append(self.config_mount)
        _validate_mount_conflicts(primary_paths, owner="profile")

        sidecar_names = [sidecar.name for sidecar in self.sidecars]
        if len(set(sidecar_names)) != len(sidecar_names):
            raise ValueError("sidecar names must be unique")
        if self.id in sidecar_names:
            raise ValueError("a sidecar must not use the profile id as its name")
        return self


class EthernetPort(_FrozenModel):
    """A local network of a site or of a node. NodalArc picks its addresses."""

    id: SegmentId = Field(
        description="Name of the network. On a node, its interface has this name too.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels for people who browse the catalog. A session cannot select by them.",
    )


class TerminalMount(_FrozenModel):
    """Terminals of one kind on a node."""

    id: Identifier = Field(
        description="Name of the mount.",
    )
    role: MountRole = Field(
        description=(
            "What the terminals are for: `access` between ground and space, `isl` inside a "
            "constellation, `crosslink` between constellations, `backbone` between relay tiers."
        ),
    )
    terminal: TerminalRef = Field(
        description="Terminal model that is mounted.",
    )
    count: PositiveInteger = Field(
        description="How many of them the node carries. Each one gets an interface of its own.",
    )
    boresight: NadirBoresight | None = Field(
        default=None,
        description=(
            "Direction the terminals face. Only `access` terminals of a satellite state it; on the "
            "ground, the site does."
        ),
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels for people who browse the catalog. A session cannot select by them.",
    )


class PayloadMount(_FrozenModel):
    """A payload on a node. It becomes a pod of its own, on a local network of the node."""

    id: Identifier = Field(
        description="Name of the mount.",
    )
    payload: PayloadRef = Field(
        description="Payload that is mounted.",
    )
    profile: ProfileRef | None = Field(
        default=None,
        description="Software to run here in place of the payload's own.",
    )
    count: PositiveInteger = Field(
        description="How many copies the node carries.",
    )
    # The Ethernet port of the mounting node whose segment the mounted
    # environment joins; also the mounted environment's interface name.
    attach: SegmentId = Field(
        description="Local network of the node that the payload joins.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description=(
            "Labels that selectors and environment variables can refer to. The payload's node "
            "carries them."
        ),
    )


class Node(_FrozenModel):
    """A model of a satellite, a ground station or a host. It has no place and no addresses; a
    site, a constellation or a space node set gives it both."""

    id: Identifier = Field(
        description="Name of the node model. The same as the file's name.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    forwarding: ForwardingClass = Field(
        description=(
            "`routed` forwards packets between networks. `host` only sends and receives its own. "
            "`bridge` and `control_only` are not supported yet."
        ),
    )
    profile: ProfileRef | None = Field(
        default=None,
        description="Software the node runs, unless its segment or its own entry states another.",
    )
    ethernet: tuple[EthernetPort, ...] = Field(
        description="Local networks the node carries.",
    )
    terminals: tuple[TerminalMount, ...] = Field(
        description="Terminals the node carries.",
    )
    payloads: tuple[PayloadMount, ...] = Field(
        description="Payloads the node carries.",
    )
    # Symbolic routing-injection intent for the segments this node carries:
    # entries name the node's own declared Ethernet ports, or `default`.
    originated_prefixes: OriginatedPrefixes | None = Field(
        default=None,
        description="Networks of the node that its router announces.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels for people who browse the catalog. A session cannot select by them.",
    )
    reference: Url | None = Field(
        default=None,
        description="Web address where the figures come from.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )

    @model_validator(mode="after")
    def _unique_component_ids(self) -> Node:
        ethernet_ids = [port.id for port in self.ethernet]
        if len(set(ethernet_ids)) != len(ethernet_ids):
            raise ValueError("node ethernet port ids must be unique")
        terminal_ids = [mount.id for mount in self.terminals]
        if len(set(terminal_ids)) != len(terminal_ids):
            raise ValueError("node terminal mount ids must be unique")
        payload_ids = [mount.id for mount in self.payloads]
        if len(set(payload_ids)) != len(payload_ids):
            raise ValueError("node payload mount ids must be unique")
        undeclared_attach = [
            mount.id for mount in self.payloads if mount.attach not in set(ethernet_ids)
        ]
        if undeclared_attach:
            raise ValueError(
                f"payload mount attach must name a declared ethernet port: {undeclared_attach}"
            )
        if self.originated_prefixes is not None:
            declared = {*ethernet_ids, "default"}
            unknown_targets = sorted(
                {
                    entry
                    for family in ("ipv4", "ipv6")
                    for entry in getattr(self.originated_prefixes, family) or ()
                    if entry not in declared
                }
            )
            if unknown_targets:
                raise ValueError(
                    "node originated_prefixes must name declared ethernet ports "
                    f"or default: {unknown_targets}"
                )
        invalid_boresights = [
            mount.id
            for mount in self.terminals
            if mount.boresight is not None and mount.role != "access"
        ]
        if invalid_boresights:
            raise ValueError(
                f"node boresight is valid only on access terminal mounts: {invalid_boresights}"
            )
        return self


class VerificationMetadata(_FrozenModel):
    """How the facts of a site were checked. NodalArc keeps it as information."""

    source: str = Field(
        description="Who or what states the facts.",
    )
    filing: str | None = Field(
        default=None,
        description="Number of the filing or licence.",
    )
    reference: Url | None = Field(
        default=None,
        description="Web address where the figures come from.",
    )
    confidence: Identifier | None = Field(
        default=None,
        description="How sure the facts are, in a word of your own.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )


class BodyFixedFrame(_FrozenModel):
    """Ties a site to the ground of a body."""

    body: BodyRef = Field(
        description="Body the site stands on.",
    )


class BodyFixedFrameWrapper(_FrozenModel):
    """A site that stands on a body and turns with it."""

    body_fixed: BodyFixedFrame = Field(
        description="Body the site stands on.",
    )


class EphemerisAnchorFrame(_FrozenModel):
    """Ties a site to a moving point."""

    frame: Identifier = Field(
        description="Name of the point.",
    )


class EphemerisAnchorFrameWrapper(_FrozenModel):
    """A site that moves with a point in space. Not supported yet."""

    ephemeris_anchor: EphemerisAnchorFrame = Field(
        description="Point the site moves with.",
    )


class SiteLocation(_FrozenModel):
    """Where a site stands on its body."""

    lat_deg: Annotated[FiniteFloat, Field(ge=-90, le=90)] = Field(
        description="Latitude, in degrees. North is positive.",
    )
    lon_deg: Annotated[FiniteFloat, Field(ge=-180, le=180)] = Field(
        description="Longitude, in degrees. East is positive.",
    )
    alt_m: FiniteFloat = Field(
        description="Height above the body's ellipsoid, in metres.",
    )


class PayloadInstallation(_FrozenModel):
    """How many copies of a payload a site installs."""

    installed_count: PositiveInteger = Field(
        description="Number of copies, at most as many as the node model mounts.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description=(
            "Labels that selectors and environment variables can refer to. The payload's node "
            "carries them."
        ),
    )


class TerminalCapabilities(_FrozenModel):
    """What the terminals can do at this site, where it is less than their model states."""

    bandwidth_mbps: DirectionalBandwidth | None = Field(
        default=None,
        description="Lower rates than the model's.",
    )
    tracking_capacity: PositiveInteger | None = Field(
        default=None,
        description="Fewer peers at once than the model's.",
    )
    max_range_km: PositiveFiniteFloat | None = Field(
        default=None,
        description="Shorter range than the model's.",
    )
    limits: TerminalLimits | None = Field(
        default=None,
        description="Narrower pointing or slower turning than the model's.",
    )
    boresight: Boresight | None = Field(
        default=None,
        description=(
            "Direction the terminals face at this site. Every `access` terminal on the ground "
            "needs one."
        ),
    )


class TerminalInstallation(_FrozenModel):
    """Terminals of one mount that a site installs."""

    installed_count: PositiveInteger = Field(
        description="Number of terminals, at most as many as the node model mounts.",
    )
    capabilities: TerminalCapabilities | None = Field(
        default=None,
        description="What the terminals can do here, where it is less than their model states.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels for people who browse the catalog. A session cannot select by them.",
    )


class SiteNode(_FrozenModel):
    """A node installed at a site."""

    id: Identifier = Field(
        description="Name of the node at this site.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    node: NodeRef = Field(
        description="Node model that is installed.",
    )
    profile: ProfileRef | None = Field(
        default=None,
        description="Software this node runs, in place of its model's or its segment's.",
    )
    terminals: dict[Identifier, TerminalInstallation] = Field(
        description=(
            "Terminals installed here, by the name of their mount. A mount you leave out is not "
            "installed."
        ),
    )
    payloads: dict[Identifier, PayloadInstallation] = Field(
        description="Payloads installed here, by the name of their mount.",
    )
    # Binds each Ethernet port the referenced node definition declares to
    # one declared site segment, port id to segment id.
    interfaces: dict[SegmentId, SegmentId] = Field(
        description=(
            "Which local network of the site each Ethernet port joins. Every port of the model "
            "needs one."
        ),
    )
    originated_prefixes: OriginatedPrefixes | None = Field(
        default=None,
        description="Networks of the site that this router announces.",
    )
    tenant_id: Identifier | None = Field(
        default=None,
        description=(
            "Group the station belongs to when stations compete for satellites. Without it, the "
            "group is `default`."
        ),
    )
    service_priority: PositiveInteger | None = Field(
        default=None,
        description=(
            "Rank of the station when stations compete for a satellite. A lower number goes first, "
            "and 10 is the usual one."
        ),
    )
    scheduling: GroundScheduling | None = Field(
        default=None,
        description=(
            "How this station picks and changes satellites. It overrides its segment's settings "
            "field by field."
        ),
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels that selectors and environment variables can refer to.",
    )


SiteFrame = BodyFixedFrameWrapper | LagrangeFrame | EphemerisAnchorFrameWrapper


class Site(_FrozenModel):
    """A place on the ground, its local networks and the nodes installed there."""

    id: Identifier = Field(
        description="Name of the site. The same as the file's name.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    verified: VerificationMetadata | None = Field(
        default=None,
        description="How the facts of the site were checked.",
    )
    # The network segments the site provides, through the same production a
    # node uses for the segments it carries. Subnets are resolver-allocated.
    ethernet: tuple[EthernetPort, ...] = Field(
        min_length=1,
        description="Local networks of the site.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels that selectors can refer to. All nodes of the site carry them.",
    )
    nodes: tuple[SiteNode, ...] = Field(
        min_length=1,
        description="Nodes installed at the site.",
    )
    frame: SiteFrame = Field(
        description="Body the site stands on.",
    )
    location: SiteLocation | None = Field(
        default=None,
        description="Where the site stands on its body.",
    )

    @model_validator(mode="after")
    def _location_matches_frame(self) -> Site:
        if isinstance(self.frame, BodyFixedFrameWrapper) and self.location is None:
            raise ValueError("body_fixed site requires location")
        if not isinstance(self.frame, BodyFixedFrameWrapper) and self.location is not None:
            raise ValueError("non-body-fixed site must not set location")
        return self

    @model_validator(mode="after")
    def _valid_segments_and_bindings(self) -> Site:
        node_ids = [node.id for node in self.nodes]
        if len(set(node_ids)) != len(node_ids):
            raise ValueError("site node ids must be unique")

        segment_ids = [segment.id for segment in self.ethernet]
        if len(set(segment_ids)) != len(segment_ids):
            raise ValueError("site ethernet segment ids must be unique")
        declared_segments = set(segment_ids)
        for node in self.nodes:
            unknown_segments = sorted(set(node.interfaces.values()) - declared_segments)
            if unknown_segments:
                raise ValueError(
                    f"site node {node.id!r} binds undeclared segment(s): {unknown_segments}"
                )
        return self


class SiteSet(_FrozenModel):
    """Sites that a session uses together."""

    id: Identifier = Field(
        description="Name of the site set. The same as the file's name.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    sites: tuple[SiteRef, ...] = Field(
        min_length=1,
        description="Sites of the set. Each appears once.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels for people who browse the catalog. A session cannot select by them.",
    )
    reference: Url | None = Field(
        default=None,
        description="Web address where the figures come from.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )

    @model_validator(mode="after")
    def _unique_sites(self) -> SiteSet:
        if len(set(self.sites)) != len(self.sites):
            raise ValueError("site_set sites must not contain duplicates")
        return self


class PlaneParams(_FrozenModel):
    """Orbital planes of a constellation."""

    count: PositiveInteger = Field(
        description="Number of planes.",
    )
    raan_spacing_deg: NonNegativeFiniteFloat = Field(
        description="Angle between one plane and the next, around the body's axis.",
    )


class Phasing(_FrozenModel):
    """How satellites are spread along their planes. Within a plane they are always evenly
    spaced."""

    mode: PhasingMode = Field(
        description=(
            "`evenly_spaced_mean_anomaly` is for a single plane, `walker_delta` and `walker_star` "
            "are for several. The plane spacing you state decides where the planes lie."
        ),
    )
    phase_offset_deg: FiniteFloat | None = Field(
        default=None,
        description=(
            "How far each plane's satellites are ahead of the plane before, in degrees along the "
            "orbit. Constellations with several planes need it."
        ),
    )


class NodeTagRule(_FrozenModel):
    """Gives a tag to some satellites of a constellation. Without a plane, a slot or a name, all
    of them get it. With planes and slots together, both must match."""

    tag: Identifier = Field(
        description="Tag to give.",
    )
    planes: tuple[NonNegativeInteger, ...] | None = Field(
        default=None,
        description="Orbital planes whose satellites get it. The first plane is 0.",
    )
    slots: tuple[NonNegativeInteger, ...] | None = Field(
        default=None,
        description="Positions in a plane whose satellites get it. The first position is 0.",
    )
    node_ids: tuple[Identifier, ...] | None = Field(
        default=None,
        description=(
            "Satellites that get it, by name, such as `sat-p00s03`. State no planes or slots "
            "beside it."
        ),
    )

    @model_validator(mode="after")
    def _valid_rule(self) -> NodeTagRule:
        if self.node_ids is not None and (self.planes is not None or self.slots is not None):
            raise ValueError("node tag rule cannot mix node_ids with plane/slot selectors")
        for field_name in ("planes", "slots", "node_ids"):
            values = getattr(self, field_name)
            if values is None:
                continue
            if not values:
                raise ValueError(f"node tag rule {field_name} must not be empty")
            if len(set(values)) != len(values):
                raise ValueError(f"node tag rule {field_name} must not contain duplicates")
        if self.planes is not None and any(plane < 0 for plane in self.planes):
            raise ValueError("node tag rule planes must be non-negative")
        if self.slots is not None and any(slot < 0 for slot in self.slots):
            raise ValueError("node tag rule slots must be non-negative")
        return self


class Constellation(_FrozenModel):
    """Many satellites of one model on evenly arranged orbits."""

    id: Identifier = Field(
        description="Name of the constellation. The same as the file's name.",
    )
    display_name: str | None = Field(
        default=None,
        description="Name the page shows.",
    )
    node: NodeRef = Field(
        description="Node model of every satellite.",
    )
    orbit: OrbitRef = Field(
        description="Orbit of the first satellite. The others are placed from it.",
    )
    planes: PlaneParams = Field(
        description="How many orbital planes there are, and how far apart.",
    )
    slots_per_plane: PositiveInteger = Field(
        description="Number of satellites in each plane.",
    )
    phasing: Phasing = Field(
        description="How satellites are spread along their planes.",
    )
    node_tags: tuple[NodeTagRule, ...] = Field(
        description="Tags for some or all satellites.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels that selectors can refer to. All satellites carry them.",
    )
    reference: Url | None = Field(
        default=None,
        description="Web address where the figures come from.",
    )
    notes: str | None = Field(
        default=None,
        description="Anything other users of this object should know.",
    )

    @model_validator(mode="after")
    def _phasing_matches_population(self) -> Constellation:
        if self.phasing.mode == "evenly_spaced_mean_anomaly":
            if self.planes.count != 1:
                raise ValueError(
                    "evenly_spaced_mean_anomaly phasing requires exactly one orbital plane"
                )
            if self.phasing.phase_offset_deg not in (None, 0.0):
                raise ValueError(
                    "single-plane evenly_spaced_mean_anomaly phasing must not declare a "
                    "non-zero inter-plane phase_offset_deg"
                )
        else:
            if self.planes.count < 2:
                raise ValueError(f"{self.phasing.mode} phasing requires at least two planes")
            if self.phasing.phase_offset_deg is None:
                raise ValueError(f"{self.phasing.mode} phasing requires phase_offset_deg")
        return self

    @model_validator(mode="after")
    def _tag_filters_exist(self) -> Constellation:
        for rule in self.node_tags:
            if rule.planes is not None and any(plane >= self.planes.count for plane in rule.planes):
                raise ValueError(
                    f"node tag rule {rule.tag!r} references a plane outside this constellation"
                )
            if rule.slots is not None and any(slot >= self.slots_per_plane for slot in rule.slots):
                raise ValueError(
                    f"node tag rule {rule.tag!r} references a slot outside this constellation"
                )
            for node_id in rule.node_ids or ():
                match = re.fullmatch(r"sat-p([0-9]+)s([0-9]+)", node_id)
                if match is None:
                    raise ValueError(
                        f"node tag rule {rule.tag!r} references unknown generated node {node_id!r}"
                    )
                plane = int(match.group(1))
                slot = int(match.group(2))
                expected = f"sat-p{plane:02d}s{slot:02d}"
                if (
                    node_id != expected
                    or plane >= self.planes.count
                    or slot >= self.slots_per_plane
                ):
                    raise ValueError(
                        f"node tag rule {rule.tag!r} references unknown generated node {node_id!r}"
                    )
        return self


class StateVector(_FrozenModel):
    """Position and speed of a satellite at one moment. Not supported yet."""

    epoch: AwareTimestamp = Field(
        description="Moment at which position and speed hold.",
    )
    frame: Identifier = Field(
        description="Coordinate frame of the numbers.",
    )
    position_km: tuple[FiniteFloat, FiniteFloat, FiniteFloat] = Field(
        description="Position as x, y and z.",
    )
    velocity_km_s: tuple[FiniteFloat, FiniteFloat, FiniteFloat] = Field(
        description="Speed as x, y and z.",
    )


class Sgp4TlePlacement(_FrozenModel):
    """A real satellite's published orbit data. Works for satellites of Earth."""

    central_body: BodyRef = Field(
        description="Body the satellite goes around. It is Earth.",
    )
    line_1: str = Field(
        min_length=1,
        description="First line of the two-line element set.",
    )
    line_2: str = Field(
        min_length=1,
        description="Second line of the two-line element set.",
    )

    @model_validator(mode="after")
    def _valid_pair(self) -> Sgp4TlePlacement:
        validate_tle_pair(self.line_1, self.line_2)
        return self


class SpaceNode(_FrozenModel):
    """One satellite. State its path as an orbit or as published orbit data."""

    id: Identifier = Field(
        description="Name of the satellite in its set.",
    )
    node: NodeRef = Field(
        description="Node model of the satellite.",
    )
    profile: ProfileRef | None = Field(
        default=None,
        description="Software this satellite runs, in place of its model's or its segment's.",
    )
    orbit: OrbitRef | None = Field(
        default=None,
        description="Orbit the satellite flies.",
    )
    sgp4_tle: Sgp4TlePlacement | None = Field(
        default=None,
        description="Published orbit data of a real satellite.",
    )
    state_vector: StateVector | None = Field(
        default=None,
        description="Position and speed at one moment. Not supported yet.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels that selectors and environment variables can refer to.",
    )
    clock: SegmentClock | None = Field(
        default=None,
        description="Clock of this satellite, in place of its segment's.",
    )

    @model_validator(mode="after")
    def _placement(self) -> SpaceNode:
        placements = (self.orbit, self.sgp4_tle, self.state_vector)
        if sum(value is not None for value in placements) != 1:
            raise ValueError("space_node requires exactly one of orbit, sgp4_tle, or state_vector")
        return self


class SpaceNodeSet(_FrozenModel):
    """Satellites you place one by one."""

    id: Identifier = Field(
        description="Name of the set. The same as the file's name.",
    )
    nodes: tuple[SpaceNode, ...] = Field(
        min_length=1,
        description="Satellites of the set.",
    )
    tags: tuple[Identifier, ...] | None = Field(
        default=None,
        description="Labels for people who browse the catalog. A session cannot select by them.",
    )

    @model_validator(mode="after")
    def _unique_node_ids(self) -> SpaceNodeSet:
        node_ids = [node.id for node in self.nodes]
        if len(set(node_ids)) != len(node_ids):
            raise ValueError("space_node_set node ids must be unique")
        return self


class _CatalogDocumentRoot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class BodyDocument(_CatalogDocumentRoot):
    """A catalog file with one body."""

    body: Body = Field(
        description="A planet or a moon.",
    )


class TerminalDocument(_CatalogDocumentRoot):
    """A catalog file with one terminal."""

    terminal: Terminal = Field(
        description="A radio or optical terminal that nodes can carry.",
    )


class PayloadDocument(_CatalogDocumentRoot):
    """A catalog file with one payload."""

    payload: Payload = Field(
        description="A computer a node carries, such as a DTN host.",
    )


class ProfileDocument(_CatalogDocumentRoot):
    """A catalog file with one profile."""

    profile: Profile = Field(
        description="Everything a node runs.",
    )


class OrbitDocument(_CatalogDocumentRoot):
    """A catalog file with one orbit."""

    orbit: Orbit = Field(
        description="An orbit that satellites and constellations can use.",
    )


class NodeDocument(_CatalogDocumentRoot):
    """A catalog file with one node model."""

    node: Node = Field(
        description="A model of a satellite, a ground station or a host.",
    )


class SiteDocument(_CatalogDocumentRoot):
    """A catalog file with one site."""

    site: Site = Field(
        description="A place on the ground, its local networks and its nodes.",
    )


class SiteSetDocument(_CatalogDocumentRoot):
    """A catalog file with one site set."""

    site_set: SiteSet = Field(
        description="Sites that a session uses together.",
    )


class ConstellationDocument(_CatalogDocumentRoot):
    """A catalog file with one constellation."""

    constellation: Constellation = Field(
        description="Many satellites of one model on evenly arranged orbits.",
    )


class SpaceNodeSetDocument(_CatalogDocumentRoot):
    """A catalog file with one space node set."""

    space_node_set: SpaceNodeSet = Field(
        description="Satellites you place one by one.",
    )
