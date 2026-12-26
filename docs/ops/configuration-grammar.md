# Configuration Grammar

This document is the sole public formal definition of the persisted NodalArc
YAML language: the reusable objects in both catalog namespaces and the session
that composes them. The strict backend models implement the structural grammar.
The shared resolver loads references, validates relationships across objects,
applies the current runtime-support gate, and produces the immutable runtime
model. The Configuration Guide explains how to use this language; it does not
define another one.

For a practical introduction and complete examples, see the
[Configuration Guide](configuration.md).

## Validation pipeline

Every deployment follows one interpretation path:

```text
YAML text
  -> strict YAML data model
  -> structural grammar in this document
  -> current-runtime support validation of the session's own declarations
  -> catalog reference resolution and segment expansion
  -> cross-object semantic validation, with current-runtime support validation
     of the referenced catalog objects, workloads, ground scheduling and bodies
  -> resolved session
```

A feature the session itself declares is refused before any reference is
resolved when the current runtime does not support it. A feature that only a
referenced catalog object declares is refused while the resolver expands that
object.

The YAML loader accepts one document and rejects duplicate mapping keys before
structural validation. Unknown mapping keys, wrong scalar kinds, invalid closed
values, malformed references, dangling references, family mismatches, and
invalid relationships are errors. Runtime-future constructs are part of the
structural language only where they are listed here; the runtime must reject
them explicitly rather than ignore or approximate them.

## Formal notation

The productions use the notation defined by ISO/IEC 14977 EBNF: `=` defines a
production, `;` terminates it, `,` concatenates terms, `|` separates
alternatives, `[...]` is optional, `{...}` repeats zero or more times, quoted
text is a terminal, and `?...?` is a special sequence whose recognition is
delegated to the named scalar validator. `(*...*)` is a remark. It says what a
production or a key is for, in the words the Session Builder shows.

YAML mappings are unordered, so applying a character-stream grammar directly
to YAML source would incorrectly make field order significant. The EBNF below
instead operates on a canonical token projection of the parsed YAML data
model:

- a mapping projects to `MappingBegin`, then each present key and value in the
  order stated by its production, then `MappingEnd`;
- a mapping whose production permits dynamic keys projects those entries in
  lexicographic key order;
- a sequence projects to `SequenceBegin`, its values in authored order, then
  `SequenceEnd`;
- mapping keys and closed string values project as their quoted terminal;
- other scalar nodes project as one token recognized by the applicable scalar
  production; and
- projection fails before EBNF recognition if a mapping contains an unlisted
  key. Duplicate keys have already failed YAML loading.

This projection is a definition used to state the language precisely. It is
not a second persisted format, a deployment artifact, or a requirement to
reorder YAML source. These base productions define the projection markers:

```ebnf
MappingBegin  = ? beginning of a YAML mapping in the canonical projection ? ;
MappingEnd    = ? end of a YAML mapping in the canonical projection ? ;
SequenceBegin = ? beginning of a YAML sequence in the canonical projection ? ;
SequenceEnd   = ? end of a YAML sequence in the canonical projection ? ;
```

EBNF is context-free and cannot express numeric comparisons, uniqueness,
reference resolution, graph acyclicity, set membership, or runtime support.
Those requirements are stated as normative semantic constraints after the
relevant productions. The executable models and shared resolver enforce both
the EBNF structure and those semantic constraints.

## Scalar types

```ebnf
Null               = ? YAML null scalar ? ;
Boolean            = ? YAML boolean scalar ? ;
String             = ? YAML string scalar ? ;
Identifier         = ? YAML string matching [a-z0-9][a-z0-9_-]* in full ? ;
RoutingAreaId      = ? nonempty YAML string matching [0-9a-f]+(\.[0-9a-f]+)* in full ? ;
NonEmptyToken      = ? nonempty YAML string containing no whitespace ? ;
Integer            = ? YAML integer scalar, excluding booleans ? ;
PositiveInteger    = ? Integer greater than zero ? ;
NonNegativeInteger = ? Integer greater than or equal to zero ? ;
FiniteNumber       = ? finite YAML integer or floating-point scalar, excluding booleans ? ;
PositiveNumber     = ? FiniteNumber greater than zero ? ;
NonNegativeNumber  = ? FiniteNumber greater than or equal to zero ? ;
Url                = ? YAML string accepted by the backend URL validator ? ;
AwareTimestamp     = ? ISO 8601 YAML string with an explicit UTC offset ? ;
IPv4Network        = ? canonical IPv4 network string in CIDR notation with no host bits ? ;
IPv6Network        = ? canonical IPv6 network string in CIDR notation with no host bits ? ;
IpNetwork          = IPv4Network | IPv6Network ;
IPv4Interface      = ? IPv4 interface string in CIDR notation ? ;
IPv6Interface      = ? IPv6 interface string in CIDR notation ? ;
RelativeAssetPath  = ? contained relative forward-slash path accepted by the backend validator ? ;
Sha256Hex          = ? lower-case YAML string containing exactly 64 hexadecimal digits ? ;
RegistryHost       = ? registry host with optional port accepted by the backend validator ? ;
PinnedImage        = ? image repository path pinned by one @sha256 digest, accepted by the backend validator ? ;
MountPath          = ? normalized absolute forward-slash container path accepted by the backend validator ? ;
EnvName            = ? YAML string matching [A-Za-z_][A-Za-z0-9_]* in full ? ;
Tags               = SequenceBegin, { Identifier }, SequenceEnd ;
```

All identifiers and closed string values are case-sensitive. Tag values are
unique within each `Tags` sequence. `RelativeAssetPath` is nonempty and rejects
roots, backslashes, repeated separators, trailing separators, and empty, dot,
or parent components. `PinnedImage` names an image by repository path and
SHA-256 digest; a mutable tag is not part of the language. `MountPath` is
absolute, is not `/`, rejects trailing or repeated separators and dot or
parent segments, and rejects the reserved `/proc`, `/sys`, `/dev`, and
`/var/run/secrets` trees.

## Catalog references and documents

Persisted catalog-valued fields contain references only. Inline copies of
catalog objects are not part of this language.

```ebnf
BodyRef          = ? catalog reference accepted by BodyRef ? ;
TerminalRef      = ? catalog reference accepted by TerminalRef ? ;
PayloadRef       = ? catalog reference accepted by PayloadRef ? ;
ProfileRef       = ? catalog reference accepted by ProfileRef ? ;
OrbitRef         = ? catalog reference accepted by OrbitRef ? ;
NodeRef          = ? catalog reference accepted by NodeRef ? ;
SiteRef          = ? catalog reference accepted by SiteRef ? ;
SiteSetRef       = ? catalog reference accepted by SiteSetRef ? ;
ConstellationRef = ? catalog reference accepted by ConstellationRef ? ;
SpaceNodeSetRef  = ? catalog reference accepted by SpaceNodeSetRef ? ;
SessionRef       = ? catalog reference accepted by SessionRef ? ;
SpaceSourceRef   = ConstellationRef | SpaceNodeSetRef ;
```

Each reference is one YAML string with this exact shape:

```text
(nodalarc|user):<family>/<component>(/<component>)*.(yaml|yml)
```

`<component>` matches `[a-z0-9][a-z0-9_-]*`. The required family is `bodies`,
`terminals`, `payloads`, `profiles`, `orbits`, `nodes`, `sites`, `site-sets`,
`constellations`, `space-node-sets`, or `sessions`, as selected by the typed
reference production. Absolute paths, backslashes, empty components, dot
components, and parent traversal are invalid.

`nodalarc:` identifies shipped, read-only product content. `user:` identifies
user-owned content. Both namespaces use the same families and grammar. To
customize a shipped object, create a new `user:` object and change the
containing reference; never edit the `nodalarc:` object in place.

Every reusable object document has exactly one wrapper. A session document is
the unwrapped `Session` mapping. `ConfigurationDocument` is the start
production for one persisted YAML document.

```ebnf
ConfigurationDocument = BodyDocument
                      | TerminalDocument
                      | PayloadDocument
                      | ProfileDocument
                      | OrbitDocument
                      | NodeDocument
                      | SiteDocument
                      | SiteSetDocument
                      | ConstellationDocument
                      | SpaceNodeSetDocument
                      | Session ;

(* A catalog file with one body. *)
(* A planet or a moon. *)
BodyDocument          = MappingBegin, "body", Body, MappingEnd ;
(* A catalog file with one terminal. *)
(* A radio or optical terminal that nodes can carry. *)
TerminalDocument      = MappingBegin, "terminal", Terminal, MappingEnd ;
(* A catalog file with one payload. *)
(* A computer a node carries, such as a DTN host. *)
PayloadDocument       = MappingBegin, "payload", Payload, MappingEnd ;
(* A catalog file with one profile. *)
(* Everything a node runs. *)
ProfileDocument       = MappingBegin, "profile", Profile, MappingEnd ;
(* A catalog file with one orbit. *)
(* An orbit that satellites and constellations can use. *)
OrbitDocument         = MappingBegin, "orbit", Orbit, MappingEnd ;
(* A catalog file with one node model. *)
(* A model of a satellite, a ground station or a host. *)
NodeDocument          = MappingBegin, "node", Node, MappingEnd ;
(* A catalog file with one site. *)
(* A place on the ground, its local networks and its nodes. *)
SiteDocument          = MappingBegin, "site", Site, MappingEnd ;
(* A catalog file with one site set. *)
(* Sites that a session uses together. *)
SiteSetDocument       = MappingBegin, "site_set", SiteSet, MappingEnd ;
(* A catalog file with one constellation. *)
(* Many satellites of one model on evenly arranged orbits. *)
ConstellationDocument = MappingBegin, "constellation", Constellation, MappingEnd ;
(* A catalog file with one space node set. *)
(* Satellites you place one by one. *)
SpaceNodeSetDocument  = MappingBegin, "space_node_set", SpaceNodeSet, MappingEnd ;
```

When a document is loaded through a catalog reference, its object `id` must
equal the referenced file stem. For a referenced session, `session.name` must
equal the file stem. Every reference must resolve in its declared namespace and
family, and the complete transitive reference graph must be acyclic.

## Body

```ebnf
(* A planet or a moon. *)
Body = MappingBegin,
       (* Name of the body. The same as the file's name. *)
       "id", Identifier,
       (* Name the page shows. *)
       "display_name", String,
       (* How strongly the body attracts, in km³/s². It sets how fast satellites go around. *)
       "gravitational_parameter_km3_s2", PositiveNumber,
       (* Average radius. NodalArc uses it for how far a high site sees below its horizon. *)
       "mean_radius_km", PositiveNumber,
       (* Radius at the equator. Orbit altitudes are counted from it. *)
       "equatorial_radius_km", PositiveNumber,
       (* Radius at the poles. Both radii together give the shape that blocks links. *)
       "polar_radius_km", PositiveNumber,
       (* Web address where the figures come from. *)
       "reference", Url,
       (* Anything other users of this object should know. *)
       [ "notes", ( String | Null ) ],
       MappingEnd ;
```

## Terminal

```ebnf
(* How fast a terminal sends and receives, in Mbit/s. *)
DirectionalBandwidth = MappingBegin,
                       (* Rate at which the terminal sends. *)
                       "transmit", PositiveNumber,
                       (* Rate at which the terminal receives. *)
                       "receive", PositiveNumber,
                       MappingEnd ;

(* Radio signal of a terminal. NodalArc keeps it as information and computes nothing from it. *)
RfSignal = MappingBegin,
           (* Radio band, such as `ka` or `s`. *)
           "band", Identifier,
           (* Carrier frequency, in hertz. *)
           "frequency_hz", PositiveNumber,
           MappingEnd ;

(* Light a terminal uses. NodalArc keeps it as information and computes nothing from it. *)
OpticalSignal = MappingBegin,
                (* Wavelength, in nanometres. *)
                "wavelength_nm", PositiveNumber,
                MappingEnd ;

(* A range of angles, in degrees. *)
AngleRange = MappingBegin,
             (* Smallest angle. *)
             "min", FiniteNumber,
             (* Largest angle. *)
             "max", FiniteNumber,
             MappingEnd ;

(* Where a terminal can point, and how fast it can turn. NodalArc makes one angle of the two ranges:
   a cone around the direction the terminal faces, or a band around the satellite's horizontal for
   links between satellites. *)
TerminalLimits = MappingBegin,
                 (* How far the terminal turns sideways. The wider of the two ranges is that angle,
                    unless this one is a full circle. *)
                 "azimuth_deg", AngleRange,
                 (* How far the terminal tilts up and down. With a full circle sideways, the lowest
                    angle decides. *)
                 "elevation_deg", AngleRange,
                 (* How fast the terminal can turn to follow a peer. Faster peers cannot be linked.
                    *)
                 "max_tracking_rate_deg_s", PositiveNumber,
                 MappingEnd ;

(* A radio or optical terminal, as a model that nodes can carry. It says what the hardware can do.
   *)
Terminal = MappingBegin,
           (* Name of the terminal. The same as the file's name. *)
           "id", Identifier,
           (* Name the page shows. *)
           "display_name", String,
           (* Radio (`rf`) or `optical`. Only terminals of one medium link to each other. *)
           "medium", ( "rf" | "optical" ),
           (* Radio band and frequency, or wavelength. *)
           "signal", ( RfSignal | OpticalSignal ),
           (* How fast the terminal sends and receives. Link speed follows from it. *)
           "bandwidth_mbps", DirectionalBandwidth,
           (* How many peers one terminal follows at once. NodalArc refuses a session that links a
              terminal with more than 1. *)
           "tracking_capacity", PositiveInteger,
           (* Farthest distance at which the terminal works. *)
           "max_range_km", PositiveNumber,
           (* Where the terminal can point, and how fast it can turn. *)
           "limits", TerminalLimits,
           (* Web address where the figures come from. *)
           "reference", Url,
           (* Anything other users of this object should know. *)
           [ "notes", ( String | Null ) ],
           MappingEnd ;
```

For every `AngleRange`, `max` must be greater than or equal to `min`. An `rf`
terminal requires `RfSignal`; an `optical` terminal requires `OpticalSignal`.
A terminal declares physical capability, not a node, address, role, placement,
or route. `signal` records the authored carrier description. The current
runtime does not perform an RF link budget or compare frequency, wavelength,
channelization, or polarization; link-rule terminal selection must therefore
name the intended compatible mounts explicitly whenever medium alone is
ambiguous.

The bandwidth is directional, and each terminal is shaped on its own. An
interface sends at its terminal's transmit rate and receives at its
terminal's receive rate, whatever terminal the other end carries. A link
direction runs at the sending end's transmit rate; when the receiving
terminal receives slower, its receive shaping limits what arrives.

## Payload

```ebnf
(* A computer a node carries, such as a DTN host. It says what the computer is and what it runs. *)
Payload = MappingBegin,
          (* Name of the payload. The same as the file's name. *)
          "id", Identifier,
          (* Name the page shows. *)
          [ "display_name", ( String | Null ) ],
          (* `routed` forwards packets between networks. `host` only sends and receives its own. *)
          "forwarding", ( "routed" | "host" ),
          (* Software the payload runs. *)
          "profile", ProfileRef,
          (* Labels for people who browse the catalog. A session cannot select by them. *)
          [ "tags", ( Tags | Null ) ],
          (* Web address where the figures come from. *)
          [ "reference", ( Url | Null ) ],
          (* Anything other users of this object should know. *)
          [ "notes", ( String | Null ) ],
          MappingEnd ;
```

A payload is a carried compute environment: the runtime environment a node
hosts on one of its Ethernet segments. It declares what it is (`forwarding`)
and what it runs (`profile`), nothing else. A payload has no Ethernet ports,
no terminal mounts, and no payload mounts, so payload composition cannot
recurse. A payload whose profile's adapter renders routing configuration
participates in the routing instances that select it, by the same rule as
every other node.

## Profile

A profile is the complete workload composition for one node: the software the
node runs. The top-level image and container fields define the primary
container. `sidecars` declares additional cooperating containers in the same
pod. A profile is a reusable catalog object; where a node acquires its profile
is defined under "Workload profile assignment".

```ebnf
ArgvSequence = SequenceBegin, String, { String }, SequenceEnd ;

Capability = "AUDIT_WRITE" | "CHOWN" | "DAC_OVERRIDE" | "FOWNER" | "FSETID"
           | "KILL" | "MKNOD" | "NET_ADMIN" | "NET_BIND_SERVICE" | "NET_RAW"
           | "SETFCAP" | "SETGID" | "SETPCAP" | "SETUID" | "SYS_ADMIN"
           | "SYS_CHROOT" ;

CapabilitySequence = SequenceBegin, { Capability }, SequenceEnd ;

(* Storage a container can write to. It is empty when the pod starts and gone when the pod ends. *)
ProfileVolume = MappingBegin,
                (* Name that mounts refer to. *)
                "name", Identifier,
                (* Only `ephemeral` exists: storage that lasts as long as the pod. *)
                "kind", "ephemeral",
                (* Where the data lives: in `memory`, or on the disk of the server (`node`). *)
                "medium", ( "memory" | "node" ),
                (* Most data it holds, in MiB. *)
                "size_mi", PositiveInteger,
                MappingEnd ;

ProfileVolumeSequence = SequenceBegin, { ProfileVolume }, SequenceEnd ;

(* Puts a volume into a container. *)
ProfileMount = MappingBegin,
               (* Name of the volume. *)
               "volume", Identifier,
               (* Directory in the container where the volume appears. *)
               "path", MountPath,
               (* Set it to true when the container must not write there. *)
               [ "read_only", Boolean ],
               MappingEnd ;

ProfileMountSequence = SequenceBegin, { ProfileMount }, SequenceEnd ;

(* An amount of processor time and memory. *)
ResourceAmounts = MappingBegin,
                  (* Processor time, in thousandths of a core. 500 is half a core. *)
                  "cpu_m", PositiveInteger,
                  (* Memory, in MiB. *)
                  "memory_mi", PositiveInteger,
                  MappingEnd ;

(* Processor time and memory a container gets. *)
ProfileResources = MappingBegin,
                   (* What is set aside for the container. Kubernetes places pods by it. *)
                   "requests", ResourceAmounts,
                   (* Most the container may use. It is not below the request. *)
                   "limits", ResourceAmounts,
                   MappingEnd ;

(* An address of one node of the session. Exactly one node may carry the tag. *)
EnvValueFrom = MappingBegin,
               (* Tag that this one node carries. *)
               "tag", Identifier,
               (* Interface of that node whose address you want. *)
               "interface", Identifier,
               (* `ipv4` or `ipv6`. *)
               "family", ( "ipv4" | "ipv6" ),
               MappingEnd ;

(* An environment variable with a value you write. *)
LiteralEnvEntry = MappingBegin,
                  (* Name of the variable. *)
                  "name", EnvName,
                  (* Value of the variable. *)
                  "value", String,
                  MappingEnd ;

(* An environment variable that holds an address of a node in the session. *)
ResolvedEnvEntry = MappingBegin,
                   (* Name of the variable. *)
                   "name", EnvName,
                   (* Node and interface whose address becomes the value. *)
                   "value_from", EnvValueFrom,
                   MappingEnd ;

EnvEntry = LiteralEnvEntry | ResolvedEnvEntry ;

EnvSequence = SequenceBegin, { EnvEntry }, SequenceEnd ;

(* Browser terminals reach the node through SSH. The image runs its own SSH server. *)
SshTerminalSurface = MappingBegin,
                     (* `ssh`: connect to the SSH server of the image. *)
                     "surface", "ssh",
                     (* Directory where NodalArc puts the public key of the session, as
                        `authorized_keys`. *)
                     "authorized_keys_path", MountPath,
                     MappingEnd ;

(* Browser terminals start a command in the node's container. *)
ExecTerminalSurface = MappingBegin,
                      (* `exec`: start a command in the container. *)
                      "surface", "exec",
                      (* Command to start, such as a shell. *)
                      "command", ArgvSequence,
                      MappingEnd ;

ProfileTerminal = SshTerminalSurface | ExecTerminalSurface ;

(* How NodalArc learns that a node works. *)
ProfileReadiness = MappingBegin,
                   (* Command that NodalArc runs in the container. The node is ready once the
                      command succeeds. *)
                   "argv", ArgvSequence,
                   (* Longest one try may take. *)
                   "timeout_seconds", PositiveInteger,
                   (* Time between two tries. *)
                   "period_seconds", PositiveInteger,
                   MappingEnd ;

(* Another container in the node's pod, beside the main one. *)
ProfileSidecar = MappingBegin,
                 (* Name of the container. *)
                 "name", Identifier,
                 (* Registry that holds the image. Without it, the profile's own registry is used.
                    *)
                 [ "registry", ( RegistryHost | Null ) ],
                 (* Image, pinned by its digest. *)
                 "image", PinnedImage,
                 (* Replaces the image's own start command. *)
                 [ "command", ( ArgvSequence | Null ) ],
                 (* Arguments for the start command. *)
                 [ "args", ( ArgvSequence | Null ) ],
                 (* Environment variables of the container. *)
                 [ "env", ( EnvSequence | Null ) ],
                 (* Linux capabilities the container needs. All others are removed. *)
                 [ "capabilities", ( CapabilitySequence | Null ) ],
                 (* `read_only`, or `ephemeral_writable` when the software must write to its own
                    files. *)
                 [ "root_filesystem", ( "read_only" | "ephemeral_writable" ) ],
                 (* Processor time and memory of the container. *)
                 "resources", ProfileResources,
                 (* Volumes the container uses. *)
                 [ "mounts", ( ProfileMountSequence | Null ) ],
                 MappingEnd ;

ProfileSidecarSequence = SequenceBegin, { ProfileSidecar }, SequenceEnd ;

(* Everything a node runs: its image, its settings and its limits. *)
Profile = MappingBegin,
          (* Name of the profile. The same as the file's name. *)
          "id", Identifier,
          (* Name the page shows. *)
          [ "display_name", ( String | Null ) ],
          (* Module that writes the node's configuration for this image, such as `frr`. Without it,
             NodalArc writes none. *)
          [ "adapter", ( Identifier | Null ) ],
          (* Registry that holds the image. *)
          "registry", RegistryHost,
          (* Image, pinned by its digest. *)
          "image", PinnedImage,
          (* Replaces the image's own start command. *)
          [ "command", ( ArgvSequence | Null ) ],
          (* Arguments for the start command. *)
          [ "args", ( ArgvSequence | Null ) ],
          (* Environment variables of the container. *)
          [ "env", ( EnvSequence | Null ) ],
          (* Linux capabilities the container needs. All others are removed. *)
          [ "capabilities", ( CapabilitySequence | Null ) ],
          (* `read_only`, or `ephemeral_writable` when the software must write to its own files. *)
          [ "root_filesystem", ( "read_only" | "ephemeral_writable" ) ],
          (* Directory where the files the adapter writes appear. It needs an adapter. *)
          [ "config_mount", ( MountPath | Null ) ],
          (* Storage the containers can write to. *)
          [ "volumes", ( ProfileVolumeSequence | Null ) ],
          (* Volumes the main container uses. *)
          [ "mounts", ( ProfileMountSequence | Null ) ],
          (* Processor time and memory of the main container. *)
          "resources", ProfileResources,
          (* How NodalArc learns that the node works. *)
          [ "readiness", ( ProfileReadiness | Null ) ],
          (* How a browser terminal reaches the node. Without it, the node has none. *)
          [ "terminal", ( ProfileTerminal | Null ) ],
          (* Further containers in the same pod. *)
          [ "sidecars", ( ProfileSidecarSequence | Null ) ],
          (* Web address where the figures come from. *)
          [ "reference", ( Url | Null ) ],
          (* Anything other users of this object should know. *)
          [ "notes", ( String | Null ) ],
          MappingEnd ;
```

The image's own entrypoint starts every container. Authored `command` and
`args` are the profile author's declaration for that image; the platform never
wraps or substitutes an entrypoint it did not author. An argv sequence has at
most 64 elements and 4096 total bytes, and every element is nonempty.

`env` declares the container's environment. Each entry sets one variable into
the container at creation. A `value` entry carries the authored string. A
`value_from` entry names one fact of the resolved session: the address, by
interface name and family, of the single node carrying the named tag. The
delivered value is the host address without its prefix length. Env names are
unique within a sequence. A `value_from` entry is invalid when its tag
matches zero nodes or more than one, when the matched node has no interface
of the named identifier, or when that interface has no address of the
requested family; the session does not run. The platform sets environment
into containers and does nothing else with it: it never reads a container's
environment, never delivers it to another node, and never changes it on a
running container. A changed resolved value is a changed workload and
replaces the pod at reconciliation.

The container pull identity is the profile `registry` joined to the
digest-pinned `image`. `registry` is a profile field because user images
legitimately live in user registries; two profiles may pull from different
registries in one session. A sidecar with an omitted or null `registry` uses
the profile registry.

Omitted `capabilities`, `volumes`, `mounts`, and `sidecars` default to empty
sequences. Omitted `root_filesystem` defaults to `read_only`. Capability values
are unique and in ascending order. Volume names are unique within a profile.
Every mount names a declared volume; an omitted `read_only` defaults to
`false`. Within any one container, mount destinations must not be equal or
nested, and `config_mount` counts as a destination of the primary container.
Sidecar names are unique and never collide with the primary container.

`adapter` names the module that translates resolved per-node facts into the
image's native configuration. A profile with a null or absent `adapter` has no
rendering step; its containers receive exactly their authored configuration.
An adapter delivers configuration three ways, and the image's entrypoint stays
its own throughout: files mounted at an authored destination, per-node
environment variables set on the container, and arguments appended to the
entrypoint. Environment and argument delivery need no authored field. File
delivery is the one surface that requires an authored destination: a non-null
`config_mount` names the read-only path where rendered per-node files arrive
and therefore requires a non-null `adapter`. Which adapter values the
installed runtime provides, and which protocols each adapter renders, is
runtime support declared by the adapter modules, not structure; an
unavailable adapter fails support validation explicitly.

`terminal` declares the landing surface for platform terminal access. An `ssh`
surface requires the image to run its own SSH daemon; the platform mounts the
per-session public key at `authorized_keys_path` and proxies to it. An `exec`
surface attaches the declared command inside the primary container. A profile
without `terminal` declines terminal access, and the browser refuses the
terminal for that node instead of dialing a pod that cannot answer.

`readiness` runs `argv` in the primary container on the declared period until
it succeeds within `timeout_seconds`; the node is not treated as ready before
that. `resources.limits` must be greater than or equal to `resources.requests`
per amount, for the profile and for every sidecar.

## Orbit

```ebnf
(* Size and shape of an orbit, as orbital elements. *)
OrbitElements = MappingBegin,
                (* Half the longest diameter of the orbit. *)
                "semi_major_axis_km", PositiveNumber,
                (* How stretched the orbit is. 0 is a circle. *)
                "eccentricity", FiniteNumber,
                MappingEnd ;

(* A circular orbit. *)
CircularShape = MappingBegin,
                (* Height above the equator's radius. *)
                "altitude_km", PositiveNumber,
                MappingEnd ;

(* An orbit given by its lowest and highest points. *)
PerigeeApogeeShape = MappingBegin,
                     (* Height of the lowest point, above the equator's radius. *)
                     "perigee_altitude_km", PositiveNumber,
                     (* Height of the highest point, above the equator's radius. *)
                     "apogee_altitude_km", PositiveNumber,
                     MappingEnd ;

OrbitShape = CircularShape | PerigeeApogeeShape ;

(* How an orbit lies in space. *)
OrbitOrientation = MappingBegin,
                   (* Tilt against the equator. 0 is over the equator, 90 is over the poles. *)
                   "inclination_deg", FiniteNumber,
                   (* Direction in which the orbit crosses the equator northward, in degrees. *)
                   "raan_deg", FiniteNumber,
                   (* Where the lowest point lies along the orbit, in degrees from the northward
                      crossing. *)
                   "argument_of_perigee_deg", FiniteNumber,
                   MappingEnd ;

(* Where a satellite is on its orbit at the epoch. *)
OrbitPhase = MappingBegin,
             (* Position along the orbit at the epoch, in degrees from the lowest point. *)
             "mean_anomaly_deg", FiniteNumber,
             MappingEnd ;

(* An orbit that satellites and constellations can use. State its size as `elements` or as `shape`.
   *)
Orbit = MappingBegin,
        (* Name of the orbit. The same as the file's name. *)
        "id", Identifier,
        (* Body the orbit goes around. *)
        "central_body", BodyRef,
        (* Time at which the position on the orbit holds. *)
        "epoch", AwareTimestamp,
        (* Size and shape as orbital elements. Leave it out when you state `shape`. *)
        [ "elements", ( OrbitElements | Null ) ],
        (* Size and shape as altitudes. Leave it out when you state `elements`. *)
        [ "shape", ( OrbitShape | Null ) ],
        (* How the orbit lies in space. *)
        "orientation", OrbitOrientation,
        (* Where the satellite is on the orbit at the epoch. *)
        "phase", OrbitPhase,
        (* How NodalArc moves the satellite. `two_body` keeps the orbit fixed, `j2_mean_elements`
           turns it as a flattened body does. `crtbp` is not supported yet. *)
        "propagator", ( "two_body" | "j2_mean_elements" | "crtbp" ),
        (* Web address where the figures come from. *)
        "reference", Url,
        (* Anything other users of this object should know. *)
        [ "notes", ( String | Null ) ],
        MappingEnd ;
```

`OrbitElements.eccentricity` is greater than or equal to zero and less than
one. In `PerigeeApogeeShape`, `apogee_altitude_km` is greater than or equal to
`perigee_altitude_km`. Exactly one of `elements` and `shape` must be non-null.

There is no session-level orbit-default object. Every orbit declares its own
propagator. SGP4 is not an `Orbit` propagator because a reusable mean-element
orbit cannot supply the spacecraft-specific TLE record SGP4 requires. TLE
placement is declared directly on a `SpaceNode`.

## Node

```ebnf
(* A local network of a site or of a node. NodalArc picks its addresses. *)
EthernetPort = MappingBegin,
               (* Name of the network. On a node, its interface has this name too. *)
               "id", Identifier,
               (* Labels for people who browse the catalog. A session cannot select by them. *)
               [ "tags", ( Tags | Null ) ],
               MappingEnd ;

(* A satellite's terminal faces the ground of the body whose stations it serves. *)
NadirBoresight = MappingBegin,
                 (* `nadir`: faces the ground. *)
                 "mode", "nadir",
                 MappingEnd ;

(* Terminals of one kind on a node. *)
TerminalMount = MappingBegin,
                (* Name of the mount. *)
                "id", Identifier,
                (* What the terminals are for: `access` between ground and space, `isl` inside a
                   constellation, `crosslink` between constellations, `backbone` between relay
                   tiers. *)
                "role", ( "access" | "isl" | "crosslink" | "backbone" ),
                (* Terminal model that is mounted. *)
                "terminal", TerminalRef,
                (* How many of them the node carries. Each one gets an interface of its own. *)
                "count", PositiveInteger,
                (* Direction the terminals face. Only `access` terminals of a satellite state it; on
                   the ground, the site does. *)
                [ "boresight", ( NadirBoresight | Null ) ],
                (* Labels for people who browse the catalog. A session cannot select by them. *)
                [ "tags", ( Tags | Null ) ],
                MappingEnd ;

(* A payload on a node. It becomes a pod of its own, on a local network of the node. *)
PayloadMount = MappingBegin,
               (* Name of the mount. *)
               "id", Identifier,
               (* Payload that is mounted. *)
               "payload", PayloadRef,
               (* Software to run here in place of the payload's own. *)
               [ "profile", ( ProfileRef | Null ) ],
               (* How many copies the node carries. *)
               "count", PositiveInteger,
               (* Local network of the node that the payload joins. *)
               "attach", Identifier,
               (* Labels that selectors and environment variables can refer to. The payload's node
                  carries them. *)
               [ "tags", ( Tags | Null ) ],
               MappingEnd ;

(* A model of a satellite, a ground station or a host. It has no place and no addresses; a site, a
   constellation or a space node set gives it both. *)
Node = MappingBegin,
       (* Name of the node model. The same as the file's name. *)
       "id", Identifier,
       (* Name the page shows. *)
       [ "display_name", ( String | Null ) ],
       (* `routed` forwards packets between networks. `host` only sends and receives its own.
          `bridge` and `control_only` are not supported yet. *)
       "forwarding", ( "routed" | "host" | "bridge" | "control_only" ),
       (* Software the node runs, unless its segment or its own entry states another. *)
       [ "profile", ( ProfileRef | Null ) ],
       (* Local networks the node carries. *)
       "ethernet", SequenceBegin, { EthernetPort }, SequenceEnd,
       (* Terminals the node carries. *)
       "terminals", SequenceBegin, { TerminalMount }, SequenceEnd,
       (* Payloads the node carries. *)
       "payloads", SequenceBegin, { PayloadMount }, SequenceEnd,
       (* Networks of the node that its router announces. *)
       [ "originated_prefixes", ( OriginatedPrefixes | Null ) ],
       (* Labels for people who browse the catalog. A session cannot select by them. *)
       [ "tags", ( Tags | Null ) ],
       (* Web address where the figures come from. *)
       [ "reference", ( Url | Null ) ],
       (* Anything other users of this object should know. *)
       [ "notes", ( String | Null ) ],
       MappingEnd ;
```

Ethernet-port ids, terminal-mount ids, and payload-mount ids are independently
unique within a node. `TerminalMount.boresight` is valid only on an `access`
mount. A satellite access mount requires `boresight: {mode: nadir}`. Nadir
refers to the body of the ground stations whose access rules select the
terminal, so a relay can point one access terminal at the Moon's stations and
another at Earth's. A terminal that access rules pair with stations on two
bodies is invalid; a terminal no access rule selects refers to the satellite's
own body. A ground
access mount must omit node-level boresight because its orientation belongs to
the site installation. A node is a reusable definition and contains no
location or addressing. A node definition's `profile` is the authored workload
default for every node instantiated from it; "Workload profile assignment"
defines how segments and placed nodes override it.

A node's Ethernet ports are the network segments it carries. Each declared
port becomes a kernel interface, named by its port id, on the node's own
runtime environment; whatever routing engine the node's profile runs sees it
as an ordinary Ethernet interface. Ground and space node definitions declare
ports through the same production. Segment subnets, like loopbacks for
generated space nodes, are resolver-allocated per placed copy; a node never
authors addresses. Terminal mounts produce resolver-owned WAN interfaces as
before.

`PayloadMount.attach` names a declared Ethernet port of the mounting node;
the mounted payload's environment attaches to that segment, and its single
Ethernet interface is named by the `attach` port id. A mount's `profile`
overrides the payload's authored profile for that installation. Mounted
payloads resolve to runtime nodes qualified by the carrier: the carrier's
runtime id, then the mount id, with a 1-based ordinal suffix when `count`
exceeds one.

A node's `originated_prefixes` is the same symbolic routing-injection
intent placed nodes carry, restricted to the node's own declared Ethernet
ports plus `default` - a carrier originates the buses it serves. On a
ground installation it combines additively with segment-apply, override,
and site-node origination. A space placement expands every payload mount
at its declared count (space has no installation map, exactly as space
terminals install at their declared counts), and members share the
carrier's motion, grid coordinates, and clock. The current runtime executes
onboard composition on space placements: declared Ethernet ports become
allocated bus segments, and payload mounts expand to member environments
riding the carrier. Ground-installed payload mounts execute the same way. A
runtime profile without payload support rejects these constructs with the
typed `UnsupportedFeature`.

## Shared placement and scheduling types

```ebnf
FiniteTriple = SequenceBegin,
               FiniteNumber, FiniteNumber, FiniteNumber,
               SequenceEnd ;

(* Position and speed of a satellite at one moment. Not supported yet. *)
StateVector = MappingBegin,
              (* Moment at which position and speed hold. *)
              "epoch", AwareTimestamp,
              (* Coordinate frame of the numbers. *)
              "frame", Identifier,
              (* Position as x, y and z. *)
              "position_km", FiniteTriple,
              (* Speed as x, y and z. *)
              "velocity_km_s", FiniteTriple,
              MappingEnd ;

(* Clock that nodes keep. *)
SegmentClock = MappingBegin,
               (* `session` follows the session's clock. `affine`, a clock that drifts, is not
                  supported yet. *)
               [ "model", ( "session" | "affine" ) ],
               (* How far the clock is ahead at the start, in seconds. Only for `affine`. *)
               [ "offset_s", ( FiniteNumber | Null ) ],
               (* How fast the clock runs. 1 is right. Only for `affine`. *)
               [ "rate", ( PositiveNumber | Null ) ],
               MappingEnd ;
```

Omitted `SegmentClock.model` defaults to `session`. A `session` clock forbids
non-null `offset_s` and `rate`. An `affine` clock requires a non-null `rate`;
`offset_s` remains optional.

```ebnf
OriginationTarget = Identifier | "default" ;

OriginationTargetSequence = SequenceBegin,
                            { OriginationTarget },
                            SequenceEnd ;

(* Networks a router announces. Name local networks the router is on, or `default` for a default
   route. *)
OriginatedPrefixes = MappingBegin,
                     (* Networks to announce over IPv4. *)
                     [ "ipv4", ( OriginationTargetSequence | Null ) ],
                     (* Networks to announce over IPv6. Naming a local network here also gives it
                        IPv6 addresses. *)
                     [ "ipv6", ( OriginationTargetSequence | Null ) ],
                     MappingEnd ;

(* Prefer the satellite that stands highest in the sky. *)
HighestElevationPolicy = MappingBegin,
                         (* Takes no settings. Write `{}`. *)
                         "highest_elevation", EmptyMapping,
                         MappingEnd ;

(* Prefer the satellite that stands lowest in the sky. *)
LowestElevationPolicy = MappingBegin,
                        (* Takes no settings. Write `{}`. *)
                        "lowest_elevation", EmptyMapping,
                        MappingEnd ;

(* Prefer the satellite that stays in view longest. *)
LongestRemainingPassPolicy = MappingBegin,
                             (* How far ahead to look. *)
                             "longest_remaining_pass", MappingBegin,
                             (* How many ticks ahead NodalArc looks for the end of a pass. *)
                             "lookahead_horizon_ticks", PositiveInteger,
                             MappingEnd,
                             MappingEnd ;

SelectionPolicy = HighestElevationPolicy
                | LowestElevationPolicy
                | LongestRemainingPassPolicy ;

(* Keep the present satellite until a new one is clearly better. *)
HysteresisPolicy = MappingBegin,
                   (* How much better the new one must be. *)
                   "hysteresis", MappingBegin,
                   (* How much better the new satellite must score than the present one. 1.1 is ten
                      percent. *)
                   "discount_factor", PositiveNumber,
                   (* Degrees above the lowest allowed elevation in which this advantage shrinks to
                      nothing. *)
                   "mask_fade_range_deg", NonNegativeNumber,
                   MappingEnd,
                   MappingEnd ;

(* Change to any satellite that is better. *)
HardReleasePolicy = MappingBegin,
                    (* Takes no settings. Write `{}`. *)
                    "hard_release", EmptyMapping,
                    MappingEnd ;

HandoverPolicy = HysteresisPolicy | HardReleasePolicy ;

EmptyMapping = MappingBegin, MappingEnd ;

RankingComponent = "service_priority"
                 | "selection_score"
                 | "per_gs_rank"
                 | "satellite_ground_terminal_capacity"
                 | "lex_pair" ;

RankingOrder = SequenceBegin,
               RankingComponent, { RankingComponent },
               SequenceEnd ;

(* How a ground station picks satellites and changes between them. A station that states one field
   must end up with all of them. Without any, NodalArc picks the nearest satellites. *)
GroundScheduling = MappingBegin,
                   (* Which satellite the station prefers. *)
                   [ "selection_policy", ( SelectionPolicy | Null ) ],
                   (* When the station leaves a satellite that still works for a better one. *)
                   [ "handover_policy", ( HandoverPolicy | Null ) ],
                   (* `mbb` brings the new link up before the old one goes down. `bbm` takes the old
                      one down first. *)
                   [ "handover_mode", ( "mbb" | "bbm" | Null ) ],
                   (* How many ticks both links stay up in a handover. At least 1 with `mbb`, 0 with
                      `bbm`. *)
                   [ "mbb_overlap_ticks", ( NonNegativeInteger | Null ) ],
                   (* Terminals kept free for a handover. 1 with `mbb`, 0 with `bbm`. *)
                   [ "mbb_reserve", ( NonNegativeInteger | Null ) ],
                   (* How many handovers a station makes at once. `all_at_once` is not supported
                      yet. *)
                   [ "handover_concurrency", ( "one_at_a_time" | "all_at_once" | Null ) ],
                   (* What decides, in order, when stations compete for a satellite. End the list
                      with `lex_pair`, which settles ties by name. All stations state the same list.
                      *)
                   [ "ranking_order", ( RankingOrder | Null ) ],
                   (* Whether a much better satellite may cut a running handover short. Only `off`
                      exists. *)
                   [ "mbb_preemption", ( "off" | Null ) ],
                   (* What happens to the old link when the new satellite is lost during a handover.
                      `hard_release` ends it, `soft_retain` keeps it if it still works. *)
                   [ "successor_abort_policy", ( "hard_release" | "soft_retain" | Null ) ],
                   (* Whether a station may take a satellite from a station of another group. Only
                      `off` exists. *)
                   [ "cross_tenant_displacement", ( "off" | Null ) ],
                   (* How many ticks a `bbm` station waits for the new link. Only 1 is supported. *)
                   [ "bbm_acquire_timeout_ticks", ( NonNegativeInteger | Null ) ],
                   MappingEnd ;
```

`OriginatedPrefixes` must contain at least one entry across its two families.
If `ranking_order` is present and non-null, its values are unique and its final
value is `lex_pair`.

A ground node that states scheduling must state every `GroundScheduling`
field, effective after precedence. A `bbm` node requires
`mbb_overlap_ticks: 0` and `mbb_reserve: 0`; an `mbb` node requires both
values to be positive. The effective values of `handover_concurrency`,
`ranking_order`, `mbb_preemption`, `successor_abort_policy`,
`cross_tenant_displacement` and `bbm_acquire_timeout_ticks` must be uniform
across the nodes that state scheduling. A node may omit scheduling; NodalArc
then chooses as `visible_candidates` defines.

## Site

```ebnf
(* How the facts of a site were checked. NodalArc keeps it as information. *)
VerificationMetadata = MappingBegin,
                       (* Who or what states the facts. *)
                       "source", String,
                       (* Number of the filing or licence. *)
                       [ "filing", ( String | Null ) ],
                       (* Web address where the figures come from. *)
                       [ "reference", ( Url | Null ) ],
                       (* How sure the facts are, in a word of your own. *)
                       [ "confidence", ( Identifier | Null ) ],
                       (* Anything other users of this object should know. *)
                       [ "notes", ( String | Null ) ],
                       MappingEnd ;

(* A site that stands on a body and turns with it. *)
BodyFixedFrame = MappingBegin,
                 (* Body the site stands on. *)
                 "body_fixed", MappingBegin,
                 (* Body the site stands on. *)
                 "body", BodyRef,
                 MappingEnd,
                 MappingEnd ;

(* A site that moves with a point in space. Not supported yet. *)
EphemerisAnchorFrame = MappingBegin,
                       (* Point the site moves with. *)
                       "ephemeris_anchor", MappingBegin,
                       (* Name of the point. *)
                       "frame", Identifier,
                       MappingEnd,
                       MappingEnd ;

(* A place near a Lagrange point, given as a position and a speed. *)
ConfiguredStateLagrange = MappingBegin,
                          (* Position and speed at one moment. *)
                          "configured_state", StateVector,
                          MappingEnd ;

(* A place at the Lagrange point itself. *)
ApproximateLagrange = MappingBegin,
                      (* Takes no settings. Write `{}`. *)
                      "lagrange_approximation", EmptyMapping,
                      MappingEnd ;

(* A path near a Lagrange point, read from a file. *)
ExternalEphemerisLagrange = MappingBegin,
                            (* Path of the file, as `path`. *)
                            "external_ephemeris", MappingBegin,
                            "path", RelativeAssetPath,
                            MappingEnd,
                            MappingEnd ;

LagrangeEphemeris = ConfiguredStateLagrange
                  | ApproximateLagrange
                  | ExternalEphemerisLagrange ;

(* Ties a node to a Lagrange point. *)
LagrangeFrame = MappingBegin,
                (* Which point, and how the node moves near it. *)
                "lagrange", MappingBegin,
                (* Heavier body of the pair. *)
                "primary_body", BodyRef,
                (* Lighter body of the pair. *)
                "secondary_body", BodyRef,
                (* Lagrange point, `l1` to `l5`. *)
                "point", ( "l1" | "l2" | "l3" | "l4" | "l5" ),
                (* How the node moves near the point. *)
                "ephemeris", LagrangeEphemeris,
                MappingEnd,
                MappingEnd ;

SiteFrame = BodyFixedFrame | LagrangeFrame | EphemerisAnchorFrame ;

(* Where a site stands on its body. *)
SiteLocation = MappingBegin,
               (* Latitude, in degrees. North is positive. *)
               "lat_deg", FiniteNumber,
               (* Longitude, in degrees. East is positive. *)
               "lon_deg", FiniteNumber,
               (* Height above the body's ellipsoid, in metres. *)
               "alt_m", FiniteNumber,
               MappingEnd ;

PortBindingMap = MappingBegin,
                 { Identifier, Identifier },
                 MappingEnd ;

(* The terminal faces straight up from its site. *)
LocalVerticalBoresight = MappingBegin,
                         (* `local_vertical`: faces straight up. *)
                         "mode", "local_vertical",
                         MappingEnd ;

(* The terminal faces one direction you state. *)
ConfiguredTopocentricBoresight = MappingBegin,
                                 (* `configured_topocentric`: faces one direction. *)
                                 "mode", "configured_topocentric",
                                 (* Compass direction the terminal faces, in degrees from north
                                    through east. *)
                                 "azimuth_deg", FiniteNumber,
                                 (* Angle above the horizon at which the terminal faces, in degrees.
                                    *)
                                 "elevation_deg", FiniteNumber,
                                 MappingEnd ;

(* The terminal can face any direction inside a window of the sky. *)
SteerableEnvelopeBoresight = MappingBegin,
                             (* `steerable_envelope`: faces anywhere inside a window. *)
                             "mode", "steerable_envelope",
                             (* Compass directions of the window, in degrees from north through
                                east. *)
                             "azimuth_deg", AngleRange,
                             (* Angles above the horizon of the window, in degrees. *)
                             "elevation_deg", AngleRange,
                             MappingEnd ;

Boresight = LocalVerticalBoresight
          | ConfiguredTopocentricBoresight
          | SteerableEnvelopeBoresight ;

(* What the terminals can do at this site, where it is less than their model states. *)
TerminalCapabilities = MappingBegin,
                       (* Lower rates than the model's. *)
                       [ "bandwidth_mbps", ( DirectionalBandwidth | Null ) ],
                       (* Fewer peers at once than the model's. *)
                       [ "tracking_capacity", ( PositiveInteger | Null ) ],
                       (* Shorter range than the model's. *)
                       [ "max_range_km", ( PositiveNumber | Null ) ],
                       (* Narrower pointing or slower turning than the model's. *)
                       [ "limits", ( TerminalLimits | Null ) ],
                       (* Direction the terminals face at this site. Every `access` terminal on the
                          ground needs one. *)
                       [ "boresight", ( Boresight | Null ) ],
                       MappingEnd ;

(* Terminals of one mount that a site installs. *)
TerminalInstallation = MappingBegin,
                       (* Number of terminals, at most as many as the node model mounts. *)
                       "installed_count", PositiveInteger,
                       (* What the terminals can do here, where it is less than their model states.
                          *)
                       [ "capabilities", ( TerminalCapabilities | Null ) ],
                       (* Labels for people who browse the catalog. A session cannot select by them.
                          *)
                       [ "tags", ( Tags | Null ) ],
                       MappingEnd ;

(* How many copies of a payload a site installs. *)
PayloadInstallation = MappingBegin,
                      (* Number of copies, at most as many as the node model mounts. *)
                      "installed_count", PositiveInteger,
                      (* Labels that selectors and environment variables can refer to. The payload's
                         node carries them. *)
                      [ "tags", ( Tags | Null ) ],
                      MappingEnd ;

TerminalInstallationMap = MappingBegin,
                          { Identifier, TerminalInstallation },
                          MappingEnd ;

PayloadInstallationMap = MappingBegin,
                         { Identifier, PayloadInstallation },
                         MappingEnd ;

(* A node installed at a site. *)
SiteNode = MappingBegin,
           (* Name of the node at this site. *)
           "id", Identifier,
           (* Name the page shows. *)
           [ "display_name", ( String | Null ) ],
           (* Node model that is installed. *)
           "node", NodeRef,
           (* Software this node runs, in place of its model's or its segment's. *)
           [ "profile", ( ProfileRef | Null ) ],
           (* Terminals installed here, by the name of their mount. A mount you leave out is not
              installed. *)
           "terminals", TerminalInstallationMap,
           (* Payloads installed here, by the name of their mount. *)
           "payloads", PayloadInstallationMap,
           (* Which local network of the site each Ethernet port joins. Every port of the model
              needs one. *)
           "interfaces", PortBindingMap,
           (* Networks of the site that this router announces. *)
           [ "originated_prefixes", ( OriginatedPrefixes | Null ) ],
           (* Group the station belongs to when stations compete for satellites. Without it, the
              group is `default`. *)
           [ "tenant_id", ( Identifier | Null ) ],
           (* Rank of the station when stations compete for a satellite. A lower number goes first,
              and 10 is the usual one. *)
           [ "service_priority", ( PositiveInteger | Null ) ],
           (* How this station picks and changes satellites. It overrides its segment's settings
              field by field. *)
           [ "scheduling", ( GroundScheduling | Null ) ],
           (* Labels that selectors and environment variables can refer to. *)
           [ "tags", ( Tags | Null ) ],
           MappingEnd ;

(* A place on the ground, its local networks and the nodes installed there. *)
Site = MappingBegin,
       (* Name of the site. The same as the file's name. *)
       "id", Identifier,
       (* Name the page shows. *)
       [ "display_name", ( String | Null ) ],
       (* How the facts of the site were checked. *)
       [ "verified", ( VerificationMetadata | Null ) ],
       (* Local networks of the site. *)
       "ethernet", SequenceBegin, EthernetPort, { EthernetPort }, SequenceEnd,
       (* Labels that selectors can refer to. All nodes of the site carry them. *)
       [ "tags", ( Tags | Null ) ],
       (* Nodes installed at the site. *)
       "nodes", SequenceBegin, SiteNode, { SiteNode }, SequenceEnd,
       (* Body the site stands on. *)
       "frame", SiteFrame,
       (* Where the site stands on its body. *)
       [ "location", ( SiteLocation | Null ) ],
       MappingEnd ;
```

A site's `ethernet` sequence declares the network segments the site provides,
through the same production a node uses for the segments it carries. Segment
ids are unique within a site. A site authors no segment subnets; segment
subnets and every member address are resolver-allocated, deterministically by
stable member id. `SiteNode.interfaces` binds each Ethernet port declared by
the referenced node definition to one declared site segment, port id to
segment id; every declared port is bound exactly once, and a binding naming
an undeclared port or segment fails resolution. The installed node's kernel
interface keeps its port id as its name, whichever segment it binds to.
Loopbacks are allocated; a site authors no addresses of any kind.

Latitude is in `[-90, 90]`; longitude is in `[-180, 180]`. Site-node ids are
unique within a site. A body-fixed site requires a non-null `location`; a
Lagrange- or ephemeris-anchored site requires `location` to be absent or
null.

The required `terminals` map is an exhaustive installation inventory, not a
patch over the referenced node definition. An omitted terminal mount has zero
installed instances at the site. The required `payloads` map records the
payload installation inventory. Every key in either map must be a mount id
declared by the referenced node definition; a present entry requires
`installed_count`, which cannot exceed the definition's mount count. Terminal capability overrides may
narrow, but never increase, the referenced terminal's directional bandwidth,
tracking capacity, maximum range, azimuth or elevation envelope, or maximum
tracking rate. Boresight is placement data and does not change the reusable
terminal. Every installed ground access mount requires a non-null boresight in
its site capability override; non-access mounts must not declare one.

An omitted `SiteNode.tenant_id` resolves to `default`. An omitted
`SiteNode.service_priority` remains unset in the resolved session and becomes
priority `10` when OME builds ground-allocation input. These fields are
allocator metadata. `tenant_id` is not a catalog namespace, authentication
identity, or storage-isolation boundary.

## Site set

```ebnf
(* Sites that a session uses together. *)
SiteSet = MappingBegin,
          (* Name of the site set. The same as the file's name. *)
          "id", Identifier,
          (* Name the page shows. *)
          [ "display_name", ( String | Null ) ],
          (* Sites of the set. Each appears once. *)
          "sites", SequenceBegin, SiteRef, { SiteRef }, SequenceEnd,
          (* Labels for people who browse the catalog. A session cannot select by them. *)
          [ "tags", ( Tags | Null ) ],
          (* Web address where the figures come from. *)
          [ "reference", ( Url | Null ) ],
          (* Anything other users of this object should know. *)
          [ "notes", ( String | Null ) ],
          MappingEnd ;
```

Site references are unique within a site set.

## Constellation

```ebnf
(* Orbital planes of a constellation. *)
PlaneParams = MappingBegin,
              (* Number of planes. *)
              "count", PositiveInteger,
              (* Angle between one plane and the next, around the body's axis. *)
              "raan_spacing_deg", NonNegativeNumber,
              MappingEnd ;

(* How satellites are spread along their planes. Within a plane they are always evenly spaced. *)
Phasing = MappingBegin,
          (* `evenly_spaced_mean_anomaly` is for a single plane, `walker_delta` and `walker_star`
             are for several. The plane spacing you state decides where the planes lie. *)
          "mode", ( "walker_delta" | "walker_star" | "evenly_spaced_mean_anomaly" ),
          (* How far each plane's satellites are ahead of the plane before, in degrees along the
             orbit. Constellations with several planes need it. *)
          [ "phase_offset_deg", ( FiniteNumber | Null ) ],
          MappingEnd ;

NonNegativeIntegerSequence = SequenceBegin,
                             NonNegativeInteger, { NonNegativeInteger },
                             SequenceEnd ;

IdentifierSequence = SequenceBegin,
                     Identifier, { Identifier },
                     SequenceEnd ;

(* Gives a tag to some satellites of a constellation. Without a plane, a slot or a name, all of them
   get it. With planes and slots together, both must match. *)
NodeTagRule = MappingBegin,
              (* Tag to give. *)
              "tag", Identifier,
              (* Orbital planes whose satellites get it. The first plane is 0. *)
              [ "planes", ( NonNegativeIntegerSequence | Null ) ],
              (* Positions in a plane whose satellites get it. The first position is 0. *)
              [ "slots", ( NonNegativeIntegerSequence | Null ) ],
              (* Satellites that get it, by name, such as `sat-p00s03`. State no planes or slots
                 beside it. *)
              [ "node_ids", ( IdentifierSequence | Null ) ],
              MappingEnd ;

(* Many satellites of one model on evenly arranged orbits. *)
Constellation = MappingBegin,
                (* Name of the constellation. The same as the file's name. *)
                "id", Identifier,
                (* Name the page shows. *)
                [ "display_name", ( String | Null ) ],
                (* Node model of every satellite. *)
                "node", NodeRef,
                (* Orbit of the first satellite. The others are placed from it. *)
                "orbit", OrbitRef,
                (* How many orbital planes there are, and how far apart. *)
                "planes", PlaneParams,
                (* Number of satellites in each plane. *)
                "slots_per_plane", PositiveInteger,
                (* How satellites are spread along their planes. *)
                "phasing", Phasing,
                (* Tags for some or all satellites. *)
                "node_tags", SequenceBegin, { NodeTagRule }, SequenceEnd,
                (* Labels that selectors can refer to. All satellites carry them. *)
                [ "tags", ( Tags | Null ) ],
                (* Web address where the figures come from. *)
                [ "reference", ( Url | Null ) ],
                (* Anything other users of this object should know. *)
                [ "notes", ( String | Null ) ],
                MappingEnd ;
```

The `planes`, `slots`, and `node_ids` sequences are individually unique.
`node_ids` cannot be combined with `planes` or `slots`. Plane and slot indexes
must exist in the constellation. Generated node ids have the canonical form
`sat-p<plane>s<slot>`, with the numeric plane and slot each padded to at least
two digits, and must name an existing plane and slot. A rule with no selector
fields applies its tag to all generated nodes.

`evenly_spaced_mean_anomaly` requires exactly one plane and an absent, null, or
zero `phase_offset_deg`. `walker_delta` and `walker_star` require at least two
planes and a non-null `phase_offset_deg`.

## Space node set

```ebnf
(* A real satellite's published orbit data. Works for satellites of Earth. *)
Sgp4TlePlacement = MappingBegin,
                   (* Body the satellite goes around. It is Earth. *)
                   "central_body", BodyRef,
                   (* First line of the two-line element set. *)
                   "line_1", String,
                   (* Second line of the two-line element set. *)
                   "line_2", String,
                   MappingEnd ;

(* One satellite. State its path as an orbit or as published orbit data. *)
SpaceNode = MappingBegin,
            (* Name of the satellite in its set. *)
            "id", Identifier,
            (* Node model of the satellite. *)
            "node", NodeRef,
            (* Software this satellite runs, in place of its model's or its segment's. *)
            [ "profile", ( ProfileRef | Null ) ],
            (* Orbit the satellite flies. *)
            [ "orbit", ( OrbitRef | Null ) ],
            (* Published orbit data of a real satellite. *)
            [ "sgp4_tle", ( Sgp4TlePlacement | Null ) ],
            (* Position and speed at one moment. Not supported yet. *)
            [ "state_vector", ( StateVector | Null ) ],
            (* Labels that selectors and environment variables can refer to. *)
            [ "tags", ( Tags | Null ) ],
            (* Clock of this satellite, in place of its segment's. *)
            [ "clock", ( SegmentClock | Null ) ],
            MappingEnd ;

(* Satellites you place one by one. *)
SpaceNodeSet = MappingBegin,
               (* Name of the set. The same as the file's name. *)
               "id", Identifier,
               (* Satellites of the set. *)
               "nodes", SequenceBegin, SpaceNode, { SpaceNode }, SequenceEnd,
               (* Labels for people who browse the catalog. A session cannot select by them. *)
               [ "tags", ( Tags | Null ) ],
               MappingEnd ;
```

Exactly one of `SpaceNode.orbit`, `SpaceNode.sgp4_tle`, and
`SpaceNode.state_vector` must be non-null. TLE lines are nonempty, form one
valid pair, and identify the same catalog number. The current SGP4 runtime is
Earth-only, so `sgp4_tle.central_body` must resolve to Earth. Space-node ids are
unique within a set. `SpaceNode` is embedded in a `SpaceNodeSet`; it is not a
standalone catalog family. A non-null `SpaceNode.clock` overrides the containing
space segment's clock for that fixed node; otherwise the node inherits the
segment clock, or the default `session` clock when neither is declared.

## Session and segments

```ebnf
(* Name and description of the session. *)
SessionMeta = MappingBegin,
              (* Name of the session. The same as the file's name. *)
              "name", Identifier,
              (* Name the page shows. *)
              [ "display_name", ( String | Null ) ],
              (* What the session is for, in your own words. *)
              [ "description", ( String | Null ) ],
              MappingEnd ;

(* Where the nodes of a ground segment stand. *)
GroundPlacement = MappingBegin,
                  (* Site set whose sites the segment uses. *)
                  "from_site_set", SiteSetRef,
                  MappingEnd ;

(* Settings for every ground station of a segment. *)
GroundApply = MappingBegin,
              (* How the stations pick and change satellites. *)
              [ "scheduling", ( GroundScheduling | Null ) ],
              (* Networks the stations' routers announce. *)
              [ "originated_prefixes", ( OriginatedPrefixes | Null ) ],
              (* Labels that selectors can refer to. All nodes of the segment carry them. *)
              [ "tags", ( Tags | Null ) ],
              MappingEnd ;

(* Which site an override is for. *)
GroundOverrideMatch = MappingBegin,
                      (* Name of the site. *)
                      "site", Identifier,
                      MappingEnd ;

(* Settings for one site, in place of the segment's. *)
GroundOverride = MappingBegin,
                 (* Site the override is for. *)
                 "match", GroundOverrideMatch,
                 (* Further labels for the nodes of this site. *)
                 [ "tags", ( Tags | Null ) ],
                 (* Replaces the segment's scheduling at this site. *)
                 [ "scheduling", ( GroundScheduling | Null ) ],
                 (* Replaces the networks the segment has this site announce. *)
                 [ "originated_prefixes", ( OriginatedPrefixes | Null ) ],
                 MappingEnd ;

(* A part of the session that is in space: a constellation or a set of satellites. *)
SpaceSegment = MappingBegin,
               (* Name of the segment. Node names begin with it. *)
               "id", Identifier,
               (* Name the page shows. *)
               [ "display_name", ( String | Null ) ],
               (* Labels that selectors can refer to. All nodes of the segment carry them. *)
               [ "tags", ( Tags | Null ) ],
               (* Clock of these nodes. Without it, they follow the session's. *)
               [ "clock", ( SegmentClock | Null ) ],
               (* Software every node of the segment runs, in place of its model's. *)
               [ "profile", ( ProfileRef | Null ) ],
               (* Constellation or space node set that supplies the satellites. *)
               "source", SpaceSourceRef,
               MappingEnd ;

(* A part of the session that is on the ground: the sites of a site set. *)
GroundSegment = MappingBegin,
                (* Name of the segment. *)
                "id", Identifier,
                (* Name the page shows. *)
                [ "display_name", ( String | Null ) ],
                (* Labels that selectors can refer to. All nodes of the segment carry them. *)
                [ "tags", ( Tags | Null ) ],
                (* Clock of these nodes. Without it, they follow the session's. *)
                [ "clock", ( SegmentClock | Null ) ],
                (* Software every node of the segment runs, in place of its model's. *)
                [ "profile", ( ProfileRef | Null ) ],
                (* Where the nodes stand. *)
                "placement", GroundPlacement,
                (* Settings for every station of the segment. *)
                [ "apply", ( GroundApply | Null ) ],
                (* Settings for single sites, in place of the segment's. *)
                [ "overrides", ( GroundOverrideSequence | Null ) ],
                MappingEnd ;

GroundOverrideSequence = SequenceBegin, { GroundOverride }, SequenceEnd ;

(* A node at a Lagrange point. Not supported yet: NodalArc refuses a session that has one. *)
LagrangeSegment = MappingBegin,
                  (* Name of the segment. *)
                  "id", Identifier,
                  (* Name the page shows. *)
                  [ "display_name", ( String | Null ) ],
                  (* Labels that selectors can refer to. All nodes of the segment carry them. *)
                  [ "tags", ( Tags | Null ) ],
                  (* Clock of these nodes. Without it, they follow the session's. *)
                  [ "clock", ( SegmentClock | Null ) ],
                  (* Software every node of the segment runs, in place of its model's. *)
                  [ "profile", ( ProfileRef | Null ) ],
                  (* Node model placed there. *)
                  "node", NodeRef,
                  (* Lagrange point the node is at. *)
                  "frame", LagrangeFrame,
                  MappingEnd ;

Segment = SpaceSegment | GroundSegment | LagrangeSegment ;
```

Ground overrides target unique site ids that exist in the segment's selected
site set. If one physical site is included by multiple ground segments, it is
instantiated once; scheduling, originated-prefix policy, and effective segment
clock must agree across those placements, while tags are combined. An omitted
segment clock is the default `session` clock for this comparison. A ground
override's non-null scheduling or originated-prefix object replaces the
corresponding segment-apply object for that site. Site-node scheduling then
overrides the resulting scheduling field by field; its unset or null fields
inherit. A site-node's originated prefixes are combined with the effective
segment-apply or ground-override prefixes rather than replacing them.

## Workload profile assignment

`profile` is readable at three levels, and resolution takes the most specific
non-null statement for each node:

1. The node definition (`Node.profile`) is the authored default for every
   node instantiated from it. A payload's `profile` is the same authored
   default for every environment mounted from it.
2. A segment `profile` overrides that default for every node the segment
   resolves.
3. A placed node's `profile` (`SpaceNode.profile` for a fixed space node,
   `SiteNode.profile` for an installed ground node) overrides both. A
   payload mount's `profile` overrides both for that mounted environment.

Every resolved runtime node must have an effective profile. A node with no
`profile` statement at any level fails resolution; there is no platform
default workload and no deference to any particular implementation. Inheriting
a node-model default is an authored statement, never a fallback. The resolved
session records, for each node, the effective profile reference and the level
that supplied it.

Each entry under `routing.domains` is an instance of one routing protocol.
Its selectors resolve against the session's nodes; the selected nodes are
inside the instance. Its participants are the selected nodes whose effective
profile's `adapter` renders routing-protocol configuration: they run the
instance's protocol. A selected node that runs no routing workload is inside
the instance without participating. Which adapters render which protocols and
capabilities is declared by the adapter modules and is runtime support. Each
participant's own adapter must render the instance's protocol, its declared
capabilities and, when BFD is enabled, its BFD timers; resolution refuses a
participant whose adapter does not, naming the node, the adapter, the instance
and the unrendered requirement.

A router forwards packets between multiple subnets and participates in the
IGPs or EGPs, or both. A router can participate in several instances. A host
is reached through a router serving its network, which originates the host's
network into its instances. A host's gateway is always a router.

A router takes part in an instance through its interfaces. Its loopback
belongs to every instance it participates in. A fixed link belongs to the
instances its two ends share. A link between two routers that share no instance
belongs to none. An access interface belongs to the instances its
router shares with the nodes it can reach over access links. An Ethernet
segment interface belongs to the instances its router shares with the
segment's other participants. When it shares none, the segment interface
belongs to every instance the router participates in. Every routing protocol
on an interface shares one BFD session with each neighbor, so the instances
that enable BFD on one interface of a router must declare the same BFD
timers.

IS-IS and OSPF areas are different things. An IS-IS router has one or more
area addresses in each IS-IS instance. Two routers of an IS-IS instance whose
area addresses share none form only a Level 2 adjacency, and each is an area
border router of the instance. An OSPF area belongs to an interface. Area
`0.0.0.0` is the backbone of an OSPF instance. Every other area of the
instance attaches to the backbone through an area border router, a router
with interfaces in the backbone and in that area. An area number is unique
only inside its instance, so two instances may number their areas alike.

`area_assignment` assigns areas per router: each IS-IS router takes one area
address, and every OSPF interface of a router, the loopback included, takes
its router's area. Resolution refuses an OSPF instance with more than one area
unless the backbone is contiguous over the instance's possible links and
every other area has an area border router joining it to the backbone. With
areas assigned per router, no router joins two OSPF areas, so a multi-area
OSPF instance is refused.

Each adapter declares how many instances of each protocol it renders on one
router. Resolution refuses a router in more instances of a protocol than its
adapter renders, naming the nodes, the instances and the adapter.

When `routing` is present, every node running a routing workload participates
in an instance, and every instance has at least one participant. With
`routing` omitted, the default instance runs IS-IS and its participants are
every node running a routing workload; each one's adapter must render IS-IS.
A session with `routing` omitted in which no node runs a routing workload runs
no routing.

These rules govern what the platform renders and delivers. They state
nothing about protocol behavior: what the running images do with their
configuration and their connected interfaces is the workload's own, observed
through measurement, never predicted or asserted by the platform. A profile
never creates, removes, or reclassifies nodes, links, or physics; it declares
what the node runs.

## Selectors and link rules

A selector is an explicit set expression. A mapping or sequence does not imply
AND or OR; only `all`, `any`, and `not` compose sets.

```ebnf
(* Which nodes something is about: an end of a link rule, a routing domain or an address pool. State
   exactly one field. ``all``, ``any`` and ``not`` combine other selectors. *)
NodeSelector = MappingBegin,
               (* Nodes that match every selector in the list. *)
               [ "all", ( NodeSelectorSequence | Null ) ],
               (* Nodes that match at least one selector in the list. *)
               [ "any", ( NodeSelectorSequence | Null ) ],
               (* Every node that does not match this selector. *)
               [ "not", ( NodeSelector | Null ) ],
               (* Nodes of this segment, or of this placement group inside a segment. *)
               [ "segment", ( Identifier | Null ) ],
               (* Nodes that carry this tag. *)
               [ "tag", ( Identifier | Null ) ],
               (* Nodes with this name inside their segment. *)
               [ "node", ( Identifier | Null ) ],
               (* Satellites in this orbital plane. The first plane is 0. *)
               [ "plane", ( NonNegativeInteger | Null ) ],
               (* Satellites at this position in their orbital plane. The first position is 0. *)
               [ "slot", ( NonNegativeInteger | Null ) ],
               MappingEnd ;

NodeSelectorSequence = SequenceBegin,
                       NodeSelector, { NodeSelector },
                       SequenceEnd ;

(* Which terminals of the selected nodes a link rule uses. State exactly one field. ``all``, ``any``
   and ``not`` combine other selectors. *)
TerminalSelector = MappingBegin,
                   (* Terminals that match every selector in the list. *)
                   [ "all", ( TerminalSelectorSequence | Null ) ],
                   (* Terminals that match at least one selector in the list. *)
                   [ "any", ( TerminalSelectorSequence | Null ) ],
                   (* Every terminal that does not match this selector. *)
                   [ "not", ( TerminalSelector | Null ) ],
                   (* Terminals the node model mounts for this use: `access` between ground and
                      space, `isl` inside a constellation, `crosslink` between constellations,
                      `backbone` between relay tiers. *)
                   [ "role", ( "access" | "isl" | "crosslink" | "backbone" | Null ) ],
                   (* Radio (`rf`) or `optical` terminals. Both ends of a link use the same medium.
                      *)
                   [ "medium", ( "rf" | "optical" | Null ) ],
                   (* Terminals of the mount with this name on the node model. *)
                   [ "mount", ( Identifier | Null ) ],
                   MappingEnd ;

TerminalSelectorSequence = SequenceBegin,
                           TerminalSelector, { TerminalSelector },
                           SequenceEnd ;

(* One end of a link rule: which nodes, and which of their terminals. *)
Endpoint = MappingBegin,
           (* Nodes at this end of the link. *)
           "select", NodeSelector,
           (* Terminals these nodes use for the link. *)
           "terminal", TerminalSelector,
           (* How high above the horizon a satellite must stand before a ground station links to it.
              Only the ground end of an access rule takes it, and a higher limit of the site still
              applies. *)
           [ "min_elevation_deg", ( FiniteNumber | Null ) ],
           MappingEnd ;

EndpointPair = SequenceBegin, Endpoint, Endpoint, SequenceEnd ;

(* Any node of one end may link to any node of the other. Links come and go as nodes move. *)
VisibleCandidatesTopology = MappingBegin,
                            (* `visible_candidates`: links come and go as nodes move. *)
                            "mode", "visible_candidates",
                            (* The most links each node holds at once on this rule. Without it, a
                               node holds as many as its matching terminals allow. *)
                            [ "n", ( PositiveInteger | Null ) ],
                            MappingEnd ;

(* Fixed neighbors, picked by distance when the session starts. Use it inside a constellation whose
   satellites keep their neighbors. *)
NearestStartTopology = MappingBegin,
                       (* `nearest_start`: neighbors are picked once, when the session starts. *)
                       "mode", "nearest_start",
                       (* The most neighbors each node gets. NodalArc picks the nearest ones at the
                          session's start and keeps them for the whole session. *)
                       "n", PositiveInteger,
                       MappingEnd ;

(* Two nodes that may link. *)
ExplicitPair = MappingBegin,
               (* One node, by its name inside its segment. *)
               "a", Identifier,
               (* The other node, by its name inside its segment. *)
               "b", Identifier,
               MappingEnd ;

(* Pairs you list yourself. No other pair links on the rule. *)
ExplicitPairsTopology = MappingBegin,
                        (* `explicit_pairs`: only the pairs you list may link. *)
                        "mode", "explicit_pairs",
                        (* Pairs that may link. List each pair once, in either order. *)
                        "pairs", SequenceBegin, ExplicitPair, { ExplicitPair }, SequenceEnd,
                        MappingEnd ;

LinkTopology = VisibleCandidatesTopology
             | NearestStartTopology
             | ExplicitPairsTopology ;

MaxLinksPerNodeMap = MappingBegin,
                     Identifier, PositiveInteger,
                     { Identifier, PositiveInteger },
                     MappingEnd ;

MaxLinksPerNode = PositiveInteger | MaxLinksPerNodeMap ;

(* Limits on a link rule besides those of its terminals. *)
LinkRuleConstraints = MappingBegin,
                      (* The most pairs this rule may give any node, as one number or one per
                         segment. NodalArc refuses a session whose rule gives a node more. *)
                      [ "max_links_per_node", ( MaxLinksPerNode | Null ) ],
                      (* The longest link this rule allows. Not supported yet: NodalArc refuses a
                         session that states it. *)
                      [ "max_range_km", ( PositiveNumber | Null ) ],
                      (* Link only nodes that see each other. Not supported yet: NodalArc refuses a
                         session that states it. *)
                      [ "require_mutual_visibility", ( Boolean | Null ) ],
                      MappingEnd ;

(* Which nodes may link to which, and with which terminals. Physics still decides when a link is
   possible. *)
LinkRule = MappingBegin,
           (* A name for the rule. Each rule of a session has its own. *)
           "id", Identifier,
           (* Set it to false to keep a rule in the file without using it. *)
           [ "enabled", Boolean ],
           (* The two ends of the link. *)
           "endpoints", EndpointPair,
           (* Which nodes of one end may link to which nodes of the other. *)
           "topology", LinkTopology,
           (* Further limits on the rule. *)
           [ "constraints", ( LinkRuleConstraints | Null ) ],
           (* Labels of your own. NodalArc keeps them and does nothing with them. *)
           [ "tags", ( Tags | Null ) ],
           MappingEnd ;
```

Each `NodeSelector` and `TerminalSelector` has exactly one non-null field. Each
`ExplicitPair` has different endpoints, and undirected explicit pairs are
unique. Omitted `LinkRule.enabled` defaults to `true`.

Link rules declare candidate permission; orbital and terminal physics still
decide whether a candidate is usable. A node selector and terminal selector
must each resolve to non-empty compatible sets. Every endpoint terminal
selector must name exactly one positive role and at most one positive medium.
After reference resolution, every endpoint must select mounts of exactly one
actual medium, and the two endpoint media must match. Omitting `medium` does not
permit an RF-to-optical candidate; the resolver derives the matched medium and
rejects ambiguous or incompatible selections before candidate generation.
The resolver derives link class from endpoint roles and resolved endpoint
bodies. Any rule with an `access` endpoint uses the access path. A non-access
rule whose possible endpoint pairs are uniformly body-local is an `isl`; one
whose possible endpoint pairs are uniformly cross-body is `inter_body`. A rule
that mixes body-local and cross-body pairs is invalid and must be split into
body-specific rules. There is no authored `class`, `kind`, or link-label field.

`Endpoint.min_elevation_deg` is in `[0, 90]` and is valid only on the ground
endpoint of an access rule. It is invalid on a space endpoint or any non-access
rule. For each ground station, the effective OME elevation mask is the maximum
of the elevation limit its site installation states for the matching terminal
and the applicable access-rule endpoint minimum. A terminal's catalog pointing
range is not a mask. A ground station in an access rule where neither is stated
is invalid. A mask below the horizon dip at the station's altitude is invalid.

`ExplicitPair.a` and `ExplicitPair.b` are local node ids within the two resolved
endpoint segments, not resolver-derived runtime node ids. Ground local ids are
site-qualified. Every pair must resolve inside the rule's selected endpoint
sets.

A link rule's topology fixes its candidate pairs. `explicit_pairs` lists them.
`nearest_start` applies a deterministic, physical-distance-ranked greedy
degree cap to the positions at the session start: no selected node has more
than `n` candidates, and a node may receive fewer when the peer's cap has
already been filled. `visible_candidates` takes every pair its endpoints
select. Physics decides when each candidate is usable.

**Stated always beats derived.** What a user states takes precedence over
what NodalArc derives, everywhere in this section.

Resolution refuses a session before it runs when `n` plus a stated
make-before-break reserve exceeds the matched installed terminals on any
node. The runtime-support gate refuses a session in which any candidate pair
has scheduling stated at both of its nodes, until that is built. Each refusal
is explicit (see "Refusals and reasons"). The rules below apply only to a
resolved session.

A node's cap on a rule is `n` when the rule states it. Otherwise it is the
matched installed terminals, less any make-before-break reserve the node's
scheduling states. An installed mount's terminals are one pool for every rule
that draws on it. At each tick, when every node's usable candidates, at both
ends, fit its cap, every usable candidate links. Otherwise the candidates are
chosen as follows:

- **Pairs with a stated chooser come first.** For a pair where one node
  states scheduling, that node chooses by its selection policy and hands over
  by its handover mode. All such pairs, across every rule drawing on the same
  terminals, are placed first, in the session's ranking order, within every
  node's cap.
- **NodalArc's default fills what is left.** For a pair where neither node
  states scheduling, NodalArc chooses in the room the stated choices leave.
  Held links that are no longer usable are released. Every other usable pair
  is then considered once, in ascending range, ties broken by node-pair
  order. It links when both nodes have room. When a node is full, the pair may
  take the place of that node's farthest default-chosen link only if it is
  strictly nearer, and it links only when every full node can give up such a
  link. Those links are released. A node brings a new link up before taking
  the old one down when its matched installed terminals exceed its cap, and
  takes the old one down first otherwise. A default-chosen link never
  displaces a stated-chosen one.
- **Pairs with scheduling at both nodes, once built.** Each node takes its
  highest-ranked usable candidates up to its cap, by its own policy,
  independently, with ties broken by node-pair order. A pair links only when
  both of its nodes took it. Each node hands over by its own mode.

NodalArc's default uses the session's allocator-wide scheduling values when
any node states scheduling. Only when none does, it uses `one_at_a_time`
handover, no preemption, `hard_release` successor abort, no cross-tenant
displacement and a one-tick break-before-make acquire. The resolved session
records which chooser chose each link, and every candidate pair that does not
link carries an explicit reason (see "Refusals and reasons").

Every unordered runtime node pair produced by enabled link rules has exactly
one owning rule; if two rules produce the same pair, resolution fails. A
terminal mount whose node chooses by policy binds to at most one enabled
rule. A per-segment `max_links_per_node` map must cover every selected node
through its segment or placement-group label.

### Refusals and reasons

Every refusal and every unlinked pair says exactly what, where, why, and what
would change it. Each carries a typed code. A refusal also names the rule, the
nodes, the terminal mount, the conflicting numbers, and where each number was
stated: the file, and the level (node model, site installation, segment
apply, override, site node, or link rule).

Refusals before a session runs:

| Code | When | What it names | What would change it |
|---|---|---|---|
| `link_rule.cap_exceeds_terminals` | `n` plus a stated reserve exceeds a node's installed terminals of the mount | Rule, node, mount, `n`, `mbb_reserve`, installed count, and where each was stated | Lower `n` or the reserve, or install more terminals of the mount |
| `unsupported.scheduling_at_both_nodes` (runtime-support gate) | A candidate pair has scheduling at both of its nodes | Rule, each such pair (all of them, or the first 20 and a count), and where each node's scheduling is stated | Remove scheduling from one side, until it is built |

The existing scheduling refusals keep their meaning and gain the same detail:
an incomplete stated scheduling block names the missing fields and the level;
`bbm`/`mbb` incoherence names the values; non-uniform allocator-wide values
name each differing node and value.

Reasons a usable candidate pair did not link at a tick. These reach the page
and the link history without substitution:

| Reason | Meaning, and what it names |
|---|---|
| `cap_full` | A node holds its cap; names the node, its cap and the links it holds |
| `taken_by_stated_choice` | A stated choice took the room first; names the node and the stated-chosen link |
| `outranked` | A stated chooser preferred another candidate; names the chooser and the candidate it took |
| `not_strictly_nearer` | The default holds a link at least as near; names both ranges |
| `not_mutual` | With scheduling at both nodes, one of them did not choose the other; names which |
| physics reasons | `los_blocked`, `range_exceeded`, `field_of_regard`, `tracking_exceeded`, with OME's measured values |

## Addressing

```ebnf
(* Gives some nodes their addresses from a range you state. *)
AddressPoolAssignment = MappingBegin,
                        (* Name of the assignment. *)
                        "id", Identifier,
                        (* Nodes that get an address. *)
                        "applies_to", NodeSelector,
                        (* IPv4 range to take addresses from. State this one, the IPv6 range or
                           both. *)
                        [ "ipv4_pool", ( IPv4Network | Null ) ],
                        (* IPv6 range to take addresses from. *)
                        [ "ipv6_pool", ( IPv6Network | Null ) ],
                        (* Prefix length of each address. Loopback addresses need it. *)
                        [ "prefix_length", ( PositiveInteger | Null ) ],
                        (* Order in which nodes get addresses. Only `by_node_order` is supported,
                           and it is what you get without this field. *)
                        [ "allocation", ( "by_node_order"
                                        | "by_attach_index"
                                        | "by_plane_slot"
                                        | "by_ground_index"
                                        | Null ) ],
                        MappingEnd ;

AddressPoolAssignmentSequence = SequenceBegin,
                                { AddressPoolAssignment },
                                SequenceEnd ;

(* Address ranges you want nodes to use. NodalArc picks addresses for everything you leave out. *)
Addressing = MappingBegin,
             (* Ranges for the loopback addresses of nodes. *)
             [ "loopbacks", ( AddressPoolAssignmentSequence | Null ) ],
             (* Ranges for the two ends of links. Not supported yet. *)
             [ "point_to_point", ( AddressPoolAssignmentSequence | Null ) ],
             (* Ranges for local networks on the ground. Not supported yet. *)
             [ "terrestrial_prefixes", ( AddressPoolAssignmentSequence | Null ) ],
             MappingEnd ;
```

An assignment has at least one non-null pool. A non-null `prefix_length` is not
shorter than any supplied pool prefix and does not exceed the address-family
maximum. An executed loopback assignment must match at least one node, declare
`prefix_length`, fit that prefix inside each selected pool, and have enough
free addresses. An omitted or null `allocation` is interpreted as
`by_node_order`.

No catalog object authors addresses. Ethernet segment subnets (site segments
and node-carried buses alike), member addresses on those segments, and
loopbacks are resolver-allocated, deterministically. Each body has one address
block per family for everything on it or in orbit around it. Each routing
instance on the body has an equal part of that block, or all of it when it is
alone there. A router in several instances draws from the first of them that has
a router of its own on the same body. A segment draws from the instance of its
first router, and a host from that of its segment. A router without an explicit
IPv4 loopback assignment receives an IPv4 loopback from its instance's block. An
IPv6 loopback exists only where an assignment with an `ipv6_pool` selects the
node. Across the fully resolved session, a loopback host address belongs to
exactly one node per address family; duplicate allocated `lo0` addresses are
invalid.

Every Ethernet segment is IPv4. A segment is also IPv6 exactly when a member
names it in `originated_prefixes.ipv6`. Every member of an IPv6 segment then
receives an IPv6 address on it. A host on an IPv6 segment receives an IPv6
default route through the same gateway as its IPv4 default route.

## Routing

```ebnf
(* Turns on MPLS forwarding in a routing domain. Takes no settings: write `{}`. *)
MplsCapability = EmptyMapping ;

(* Turns on segment routing in a routing domain. *)
SegmentRoutingCapability = MappingBegin,
                           (* How segments travel in packets. Only `mpls` exists. *)
                           "data_plane", "mpls",
                           MappingEnd ;

MplsDataPlaneSequence = SequenceBegin, { "mpls" }, SequenceEnd ;

(* Turns on traffic engineering information in a routing domain. *)
TrafficEngineeringCapability = MappingBegin,
                               (* Data planes the information is for. Only `mpls` exists. *)
                               [ "data_planes", ( MplsDataPlaneSequence | Null ) ],
                               MappingEnd ;

(* What a routing domain does besides plain IP routing. Only IS-IS and OSPF take it. *)
RoutingCapabilities = MappingBegin,
                      (* MPLS forwarding. *)
                      [ "mpls", ( MplsCapability | Null ) ],
                      (* Segment routing. *)
                      [ "segment_routing", ( SegmentRoutingCapability | Null ) ],
                      (* Traffic engineering information. *)
                      [ "traffic_engineering", ( TrafficEngineeringCapability | Null ) ],
                      MappingEnd ;

(* Puts satellites or ground stations into one area. *)
AreaMapping = MappingBegin,
              (* Orbital planes whose satellites belong to the area. The first plane is 0. *)
              [ "planes", ( NonNegativeIntegerSequence | Null ) ],
              (* Ground stations that belong to the area, by name, or `all`. *)
              [ "ground_stations", ( "all" | IdentifierSequence | Null ) ],
              (* Number of the area: `49.0001` for IS-IS, `0.0.0.0` for OSPF. *)
              "area_id", RoutingAreaId,
              MappingEnd ;

AreaMappingSequence = SequenceBegin, { AreaMapping }, SequenceEnd ;

(* How routers of a domain are divided into areas. OSPF works with one area only. *)
AreaAssignment = MappingBegin,
                 (* `flat` puts all routers in one area, `per_plane` makes one per orbital plane,
                    `stripe` one per group of planes. `explicit` uses the areas you list. *)
                 "strategy", ( "flat" | "per_plane" | "stripe" | "explicit" ),
                 (* Area of ground stations. With `flat`, it is the area of every router. *)
                 [ "gs_area_id", ( RoutingAreaId | Null ) ],
                 (* How many neighboring planes share an area. Only for `stripe`. *)
                 [ "planes_per_stripe", ( PositiveInteger | Null ) ],
                 (* Areas you list yourself. Only for `explicit`. *)
                 [ "assignments", ( AreaMappingSequence | Null ) ],
                 MappingEnd ;
```

An `AreaMapping` has a non-null `planes` or `ground_stations` target, and each
sequence is unique. For `flat` and `per_plane`, `planes_per_stripe` and
`assignments` are absent or null. `stripe` requires `planes_per_stripe` and
forbids a non-null `assignments`. `explicit` requires non-null `assignments`
and forbids a non-null `planes_per_stripe`.

Area assignment is valid only for IS-IS and OSPF. An OSPF area id is a
canonical dotted IPv4 address such as `0.0.0.0`. An IS-IS area id is a
lower-case token containing one two-hex-digit group followed by zero to six
four-hex-digit dotted groups, such as `49` or `49.0001`.

With no area assignment, or with `strategy: flat`, every node uses
`gs_area_id` when it is present; otherwise the default is `49.0001` for IS-IS
and `0.0.0.0` for OSPF. `per_plane` derives one area per satellite plane and
uses `gs_area_id` or the protocol default for ground nodes. `stripe` groups
satellite planes by `planes_per_stripe` and uses the same ground fallback.
For plane or stripe index `i`, starting at zero, the derived area is
`49.<i + 1 as four zero-padded decimal digits>` for IS-IS and
`0.0.0.<i + 1>` for OSPF. For `stripe`, `i` is integer division of the plane
index by `planes_per_stripe`. Derived OSPF area indexes cannot exceed `255`,
and derived IS-IS indexes cannot exceed `9999` under the current four-digit
format. `per_plane` and `stripe` require at least one selected satellite.
Areas are assigned per router, so an OSPF assignment that yields more than
one area is refused (see "Workload profile assignment"); IS-IS routers in
different areas meet at Level 2.
Every satellite selected by a non-flat strategy requires a resolved plane, so
orbit-placed fixed nodes without plane facts cannot use those strategies. An
`explicit` assignment may select only ground nodes; when it selects
satellites, every selected satellite plane must be mapped exactly once. Ground
station targets are site-qualified local node ids, and duplicate or unknown
targets are invalid. An explicitly unmapped ground node uses `gs_area_id` or
the protocol default.

```ebnf
(* How long a router waits before it computes routes again after a change. Short waits react faster,
   long ones save work while links change often. *)
SpfThrottle = MappingBegin,
              (* Wait after the first change. *)
              [ "init_delay_ms", NonNegativeInteger ],
              (* Wait after further changes that follow soon. *)
              [ "short_delay_ms", NonNegativeInteger ],
              (* Wait while changes keep coming. *)
              [ "long_delay_ms", NonNegativeInteger ],
              (* Quiet time after which the router starts again with the first wait. IS-IS only,
                 2000 without it. *)
              [ "holddown_ms", ( NonNegativeInteger | Null ) ],
              (* Time in which changes count as one event. IS-IS only, 500 without it. *)
              [ "time_to_learn_ms", ( NonNegativeInteger | Null ) ],
              MappingEnd ;

(* BFD, which finds a dead neighbor faster than routing hellos do. *)
BfdConfig = MappingBegin,
            (* Set it to true to use BFD in this domain. *)
            [ "enabled", Boolean ],
            (* How many packets in a row must be missing before the neighbor counts as dead. *)
            [ "detect_multiplier", PositiveInteger ],
            (* Shortest time between packets this router is ready to receive. *)
            [ "rx_interval_ms", PositiveInteger ],
            (* Shortest time between packets this router sends. *)
            [ "tx_interval_ms", PositiveInteger ],
            MappingEnd ;

(* Timers of IS-IS or OSPF in one domain. *)
RoutingTimers = MappingBegin,
                (* Seconds between two hellos. *)
                [ "hello_interval_s", PositiveInteger ],
                (* Seconds without a hello after which a neighbor counts as gone. Longer than the
                   hello interval. *)
                [ "hold_interval_s", PositiveInteger ],
                (* How long a router waits before it computes routes again. *)
                [ "spf", SpfThrottle ],
                (* BFD settings. *)
                [ "bfd", BfdConfig ],
                MappingEnd ;

(* Routers that run one routing protocol together. *)
RoutingDomain = MappingBegin,
                (* Name of the domain. *)
                "id", Identifier,
                (* `isis`, `ospf` or `static`. `bgp` is not supported yet. *)
                "protocol", ( "isis" | "ospf" | "bgp" | "static" ),
                (* MPLS, segment routing and traffic engineering. *)
                [ "capabilities", ( RoutingCapabilities | Null ) ],
                (* Nodes of the domain. A node that matches any selector belongs to it. *)
                "selectors", SequenceBegin, NodeSelector, { NodeSelector }, SequenceEnd,
                (* How the routers are divided into areas. Only for IS-IS and OSPF. *)
                [ "area_assignment", ( AreaAssignment | Null ) ],
                (* Protocol timers. Only for IS-IS and OSPF. *)
                [ "timers", ( RoutingTimers | Null ) ],
                MappingEnd ;

(* Announces a domain's addresses as one route. *)
AggregateOf = MappingBegin,
              (* Only `originated` exists: the address block that the routers of the `from` domain
                 take their addresses from. *)
              "aggregate_of", "originated",
              MappingEnd ;

IpNetworkSequence = SequenceBegin, { IpNetwork }, SequenceEnd ;

(* What one routing domain announces to another. *)
ExportRule = MappingBegin,
             (* Domain whose networks are announced. *)
             "from", Identifier,
             (* Domain that gets the routes. *)
             "to", Identifier,
             (* What to announce: the domain's address block, or networks you write. `0.0.0.0/0` is
                a default route. *)
             "prefixes", ( IpNetworkSequence | AggregateOf ),
             (* Set it to true to also announce what the `from` domain has learned from other
                domains. *)
             [ "transit", ( Boolean | Null ) ],
             MappingEnd ;

(* Lets two routing domains reach each other. *)
RoutingBoundary = MappingBegin,
                  (* How the two domains exchange routes where their routers share a site network or
                     a link: `static` uses static routes and `bgp` external BGP. `isis`, `ospf` and
                     `dtn_bundle` are not supported yet. Without it, the domains meet at the routers
                     that belong to both. *)
                  [ "protocol", ( "static" | "isis" | "ospf" | "bgp" | "dtn_bundle" | Null ) ],
                  (* MPLS, segment routing and traffic engineering between the two domains. *)
                  [ "capabilities", ( RoutingCapabilities | Null ) ],
                  (* Protocol timers. Only for IS-IS, OSPF and BGP. *)
                  [ "timers", ( RoutingTimers | Null ) ],
                  (* Routers where the domains meet. One end of a link is enough. Without it, they
                     meet everywhere they can. *)
                  [ "at", ( NodeSelector | Null ) ],
                  (* What each domain announces to the other. *)
                  "export", SequenceBegin, ExportRule, { ExportRule }, SequenceEnd,
                  MappingEnd ;

(* Which routers run which protocol. Without it, every router runs IS-IS in one domain. *)
Routing = MappingBegin,
          (* Routing domains of the session. *)
          "domains", SequenceBegin, RoutingDomain, { RoutingDomain }, SequenceEnd,
          (* Which domains reach each other, and how. *)
          [ "boundaries", ( RoutingBoundarySequence | Null ) ],
          MappingEnd ;

RoutingBoundarySequence = SequenceBegin, { RoutingBoundary }, SequenceEnd ;
```

The first three `SpfThrottle` fields default, in field order, to `50`, `200`,
and `1000` milliseconds. For IS-IS, the resolver supplies `2000` and `500`
milliseconds when `holddown_ms` and `time_to_learn_ms` are omitted. OSPF
forbids non-null `holddown_ms` and `time_to_learn_ms`. `BfdConfig` defaults are
`false`, `3`, `300`, and `300`.
`RoutingTimers.hello_interval_s` defaults to `1`, `hold_interval_s` defaults to
`3`, and omitted `spf` and `bfd` fields default to their respective default
objects. The hold interval must exceed the hello interval. A non-null `timers`
field is valid only for `isis` and `ospf`, and on a boundary for `bgp`.

Instance ids (the `id` of each `routing.domains` entry) are unique. When
`routing` is present, every node running a routing workload participates in
an instance, and every instance has at least one participant; "Workload
profile assignment" defines participation and routers. An enabled non-access
rule that can join two routers sharing no instance requires a boundary.

Two IS-IS instances, or two OSPF instances with the same timers and area, become
one instance where both run on one link or one Ethernet segment. A session is an
error when a terminal that can carry links inside one of them can also link to a
router of the other whose terminal does the same, or when an Ethernet segment has
two routers of each.

A boundary's exports join exactly two different, existing instances.

- With `protocol`, the two instances meet wherever a router of each, neither in
  both, shares an Ethernet segment or can be joined by an enabled link rule. The
  two routers exchange routes by that protocol. `capabilities` and `timers` mean
  what they mean in a domain.
- Without `protocol`, the two instances meet at every router that participates
  in both. There is at least one such router, each instance has a router outside
  the other, and both run IS-IS or OSPF.

`at` keeps the places with a selected router at either end. A boundary that
meets nowhere is an error. `static` needs links whose two ends stay the same: a
place on a link whose terminals take other peers over time is an error.

With `bgp` the two routers of a place run external BGP. On a shared Ethernet
segment they are neighbors by their addresses there. Over a link the neighbor is
the interface, so a link that moves finds the router at its new far end. Each
instance has a private autonomous system number, 64512 and up in name order.
`timers.hello_interval_s` is the keepalive interval and `hold_interval_s` the
hold time, 3 to 65535 seconds; BGP has no `spf` timers. Every router at a place
also runs BGP with every other such router of its own instance, from loopback to
loopback, so the instance agrees on the best way out. They exchange IPv6 routes
where both have an IPv6 loopback, and `transit` passes on IPv6 routes only
there. A router speaks BGP for one instance. An IS-IS instance that exchanges
routes by `bgp` has one area. A session over a link takes whichever router is at
the far end, so it is an error when `at` leaves out a link between two routers
that both have such sessions on the terminals that would carry it.

`aggregate_of: originated` is the `from` instance's address block: its block on
each body it is on, and the fewest prefixes that hold the loopbacks it has from
an `addressing.loopbacks` range and none of another instance. A literal prefix
sequence is announced as written. `0.0.0.0/0` and `::/0` are default routes.

An export with `transit: true` also announces what the `from` instance learns
from other instances, except the `to` instance's own block. Without it an
instance announces nothing it has learned. With static routes, instances that
pass routes on to each other in a ring can keep a route after its network is
gone, or send packets around the ring. A BGP route carries the path it came by,
and an instance takes no route that has already passed through it.

At routers in both instances, a block is announced by the routers of the `from`
instance that are on the ground, or by all of its routers outside the other
instance when none is on the ground. A router in both passes a block or a
literal prefix on while its routing table holds it from the `from` instance, and
passes a default on while it holds the `from` instance's block. With `static`,
the receiving router holds each announced prefix toward the other router: its
address on the Ethernet segment they share, or its loopback over a link.

With `bgp`, a router announces its instance's block, or a literal prefix inside
it, while it has a route from the instance to another router's network in it. A
prefix that holds only its own networks it announces always. It announces a
default while it has a route from the instance to another router's network in the
block, and a literal prefix outside the block while it has exactly that route. In
an instance of one router, or without IS-IS or OSPF, it announces them always.
The receiving router accepts only what the other instance's exports announce to
its own, and brings it into its instance.

A block has no route in an address family that a receiving router does not
carry, or in which the other router has no such address. A literal prefix of
such a family is an error.

When `routing` is omitted and at least one node runs a routing workload, the
resolver creates `default_domain`, running IS-IS over every such node. A
session with no `routing` block in which any such node's adapter cannot render
IS-IS is refused; declare routing explicitly. When `routing` is omitted and no
node runs a routing workload, the session runs no routing.

## Simulation, time, and dispatch

```ebnf
(* Most pairs of nodes that link rules may produce. It protects you from a rule that selects far
   more than you meant. *)
CandidateLimits = MappingBegin,
                  (* Most pairs one rule may produce. *)
                  "max_pairs_per_rule", PositiveInteger,
                  (* Most pairs all rules together may produce. *)
                  "max_pairs_per_tick", PositiveInteger,
                  MappingEnd ;

(* How NodalArc works out the session's links. *)
Simulation = MappingBegin,
             (* Most pairs of nodes that link rules may produce. A session with several segments and
                a link rule needs it. *)
             [ "candidate_limits", ( CandidateLimits | Null ) ],
             (* `terminal_physics` applies every limit of a terminal. `geometry_only` ignores them
                and asks only whether the satellite is in view, high enough. *)
             [ "ground_link_model", ( "geometry_only" | "terminal_physics" ) ],
             (* Set it to true when you choose `geometry_only`, to say you know that terminal limits
                are ignored. *)
             [ "acknowledge_geometry_only", Boolean ],
             MappingEnd ;

(* When the session starts, and how its clock runs. *)
TimeConfig = MappingBegin,
             (* Date and time at which simulated time starts. *)
             "start_time", AwareTimestamp,
             (* Simulated seconds between two looks at the geometry. *)
             "step_seconds", PositiveNumber,
             (* How fast simulated time runs when the session starts. 1 is real time, 10 is ten
                times faster. *)
             "compression", PositiveNumber,
             MappingEnd ;

(* How links get their delay. *)
Dispatch = MappingBegin,
           (* Only `ome` exists: delays come from the computed geometry. *)
           "latency_authority", "ome",
           (* How many ticks old a computed delay may be when it is applied. 3 without this block.
              *)
           "max_latency_age_ticks", PositiveInteger,
           MappingEnd ;

(* A session: what is in it, what may link, how it routes and when it starts. *)
Session = MappingBegin,
          (* Name and description. *)
          "session", SessionMeta,
          (* Satellites and ground sites of the session. *)
          "segments", SequenceBegin, Segment, { Segment }, SequenceEnd,
          (* Which nodes may link to which. *)
          [ "link_rules", ( LinkRuleSequence | Null ) ],
          (* Address ranges you want nodes to use. *)
          [ "addressing", ( Addressing | Null ) ],
          (* Which routers run which protocol. Without it, every router runs IS-IS in one domain. *)
          [ "routing", ( Routing | Null ) ],
          (* How NodalArc works out the links. *)
          [ "simulation", ( Simulation | Null ) ],
          (* When the session starts, and how its clock runs. *)
          "time", TimeConfig,
          (* How links get their delay. *)
          [ "dispatch", ( Dispatch | Null ) ],
          MappingEnd ;

LinkRuleSequence = SequenceBegin, { LinkRule }, SequenceEnd ;
```

Segment ids and link-rule ids are independently unique. A session with more
than one segment and at least one link rule must declare
`simulation.candidate_limits`; the static and materialized candidate counts
must remain within both limits. If `dispatch` is omitted, the resolver supplies
`latency_authority: ome` and `max_latency_age_ticks: 3`.

`simulation.ground_link_model` defaults to `terminal_physics`, and
`acknowledge_geometry_only` defaults to `false`. Selecting `geometry_only`
requires `acknowledge_geometry_only: true`; the acknowledgement is invalid for
`terminal_physics`. Geometry-only mode is an explicit experimental waiver, not
an inferred fallback.

A session does not declare ephemeris data. The platform selects the data files
for the bodies the session uses, and the resolved session records each selected
file with its SHA-256.

A tick reads the data at other times than its own. Body samples for the page
reach one hour before the tick and six hours after it. The ground-pass
lookahead reads ahead to the end of its horizon. A signal reads the data at
both ends of its travel time. The usable interval of a session is the span in
which every read of every tick lies inside the data. Resolution refuses a
session whose `time.start_time` lies outside the usable interval. A seek outside the
interval is refused with `400 playback.ephemeris_coverage`. The refusal
message names the limiting body and the usable interval. A running clock
pauses at the last tick inside the interval. The state then reports
`playback_pause_reason` as `ephemeris_coverage_ended`. The state's
`playback_coverage` holds the limiting body and the interval. A resume is
refused with `409 playback.ephemeris_coverage_ended`. A seek back into the
interval runs the clock again. No reading of the data is extrapolated.

## Resolver-wide constraints

The following relationships are semantic parts of the language even though
they span more than one YAML document and therefore are not expressible by the
context-free EBNF alone:

- Every reference loads exactly one document of the declared family.
- A session resolves at least one runtime node and at least one active body.
- Conflicting physical facts for the same body id are invalid.
- A `lo0` host address is globally unique per address family across all
  resolved nodes, independent of which site, segment, or pool supplied it.
- Runtime node ids are resolver-owned. Space ids are the normalized segment id
  plus the local space-node id; ground ids are the normalized site id plus the
  site-node id, independent of which ground segment placed the site.
  Underscores normalize to hyphens. The result must be globally unique,
  lower-case DNS-label safe, and no longer than 63 characters; otherwise
  resolution fails before Kubernetes objects are created.
- A link endpoint resolves nodes from a coherent segment or shared placement
  group and finds compatible installed terminal mounts.
- Each unordered candidate node pair from enabled link rules is owned by
  exactly one link rule.
- Runtime node-selector tags come from segment and placement facts: generated
  space nodes receive space-segment tags, constellation tags, and matching
  `node_tags`; fixed space nodes receive space-segment and `SpaceNode.tags`;
  ground nodes receive ground-segment/apply/override, site, and site-node tags.
  Tags on reusable node definitions, mounts, site sets, and space-node sets
  remain catalog metadata. Tag text never defines physics, link class, routing,
  addressing, scheduling, or actuation.
- Site-level scheduling overrides segment scheduling field by field. A matching
  ground override replaces the segment apply value for scheduling and
  originated-prefix intent; at most one override targets a site.
- `originated_prefixes` is routing-injection intent, expressed symbolically:
  each entry is a declared segment id, resolving to that segment's allocated
  subnet in the list's address family, or the token `default` for the default
  route. No literal prefix appears in configuration. A segment id entry must
  name a segment the originating node is bound or attached to. Origination
  never allocates or infers address ownership, and a segment is never
  advertised merely because it exists. An `ipv6` entry naming a segment is
  the declaration that makes the segment IPv6.
- A node carries an address family when it holds a loopback or segment
  address in that family or originates prefixes in it. No other statement
  gives a node a family. A routed node's kernel forwards exactly the
  families it carries, a host's kernel forwards neither family, and a
  node's routing configuration routes exactly the families it carries. A
  routing instance refuses a participant that carries a family its adapter
  does not route.
- Every resolved node has exactly one effective workload profile, taken from
  the most specific of its own node entry, its segment, and its node model. A
  node with no profile statement at any level fails resolution. The resolved
  session records the effective reference and the supplying level.
- A routing instance's participants are its selected nodes whose adapter
  renders the instance's protocol and declared capabilities; a selected node
  running no routing workload is inside the instance without participating.
  Every node running a routing workload participates in an instance when
  `routing` is present. These checks validate platform rendering only; they
  assert nothing about protocol behavior.
- A router forwards packets between multiple subnets and participates in the
  IGPs or EGPs, or both. A router can participate in several instances.
- Each interface of a router belongs to the instances derived in "Workload
  profile assignment". A router in more instances of a protocol than its
  adapter renders is refused with a typed reason. Instances that enable BFD on
  one interface of a router declare the same BFD timers.
- An OSPF instance with more than one area has a contiguous backbone over its
  possible links and an area border router joining every other area to it.
- Every `value_from` entry of every effective profile resolves against the
  session's nodes: exactly one node carries the tag, that node declares the
  named interface, and the interface carries the requested address family.
  Any mismatch refuses resolution.
- Adapter availability is runtime support. Structural validity of an
  `adapter` value never implies the installed runtime provides that adapter.
- Routing failure, lack of convergence, and unreachable destinations remain
  valid experimental results. Resolution does not fabricate routes or links.

## Current runtime support

Structural validity does not imply that the installed runtime can execute a
construct. The production profile currently supports:

- `constellation`, `space_node_set` with orbit- or Earth-TLE-placed nodes, and
  body-fixed ground-site-set segments;
- Earth, Luna and Mars body facts;
- `two_body` and `j2_mean_elements` reusable-orbit propagation;
- Earth `sgp4_tle` placement on fixed space nodes;
- `session` clocks;
- `visible_candidates`, `nearest_start`, and `explicit_pairs` topology modes.
  A `visible_candidates` rule assigns a terminal of each node for each pass,
  between a ground station and a space node and between two space nodes
  alike; `n` caps the links a node holds on the rule;
- ground stations with or without stated scheduling: NodalArc chooses the
  links of a station that states none;
- the `max_links_per_node` link constraint;
- loopback address pools using `by_node_order` allocation;
- the `routed` and `host` forwarding classes; `bridge` and `control_only` are
  refused with a typed reason;
- IS-IS, OSPF, and static FRR routing instances. The FRR adapter renders one
  IS-IS instance, one OSPF instance, and any number of static instances on
  one router;
- IPv4 and IPv6 on IS-IS, OSPF, and static instances. IS-IS routes IPv6 in its
  IPv6 unicast topology, on an interface only where a possible neighbor
  carries IPv6, so IPv6 follows only adjacencies whose two ends carry IPv6. OSPF participants that carry IPv6 run OSPFv3 beside OSPFv2,
  with the same router id, areas, costs, timers, and BFD;
- MPLS, segment routing, and traffic engineering on IS-IS and OSPF
  instances, for IPv4;
- BFD on IS-IS and OSPF instances, within the detect multiplier and interval
  ranges the FRR adapter declares, on every interface where the IGP runs
  actively: point-to-point links and site LANs with another participant of
  the instance. IS-IS BFD is refused on an interface of an IPv6 router that
  reaches both IPv6 and IPv4-only neighbors, since FRR's isisd starts BFD
  there only toward neighbors that carry IPv6;
- routing boundaries at routers in both instances, and with `protocol` `static` or
  `bgp`;
- serialized ground handovers with `handover_concurrency: one_at_a_time`, at
  most one reserved MBB overlap, and one-tick BBM acquisition;
- workload profiles at all three assignment levels, with the `frr` adapter
  and adapter-free application profiles;
- payload mounts and node-carried Ethernet segments, on ground installations
  and space placements alike.

The following structurally valid constructs are currently rejected before
runtime execution:

- Lagrange segments and non-body-fixed ground sites;
- raw state-vector space-node placement;
- `crtbp` propagation;
- `affine` clocks;
- `max_range_km` and `require_mutual_visibility` link constraints;
- `handover_concurrency: all_at_once`, `mbb_reserve` above 1, and
  `bbm_acquire_timeout_ticks` values other than 1;
- point-to-point and terrestrial-prefix pools;
- `by_attach_index`, `by_plane_slot`, and `by_ground_index` allocation;
- BGP routing instances;
- routing capabilities on BGP or static instances;
- BFD timers outside the ranges the participant's adapter renders;
- a routing-instance participant whose adapter does not render the
  instance's protocol, capabilities or BFD timers;
- routing boundaries with `protocol` `isis`, `ospf` or `dtn_bundle`;
- an access link between ground stations on two bodies (a direct
  surface-to-surface link across bodies);
- scheduling stated at both nodes of one candidate pair;
- bodies other than Earth, Luna and Mars;
- workload adapters other than `frr`;
- SGP4 and analytic propagators mixed under one central body, until they
  share a body-fixed rotation authority;
- link rules selecting a terminal whose `tracking_capacity` exceeds one;
- access selections that give one station heterogeneous terminal physics
  or divergent per-rule elevation masks.

Unsupported features fail explicitly. They are never silently removed,
flattened, translated to another feature, or treated as successful execution.
