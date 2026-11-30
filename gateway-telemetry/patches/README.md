# Reported-only OpenCodex telemetry

This is a local companion patch, not an upstream OpenCodex release.

- Source baseline: `8ef15263e6a4318adc15db83dd054adde07d0ee0`
- Source changes: `2.100.10-reported-only.patch`
- Build runtime: Bun `1.4.4` (`38afee6c8`), Windows x64
- Wire contract: `reported-only-v1`
- Runtime package: `../../gateway-patches/ocx-2.100.10-reported-only.ocxpatch`

Apply the source patch to a clean baseline checkout with `git apply`, install its
existing dependencies, build the GUI as required by that checkout, and execute
`bun scripts/build-standalone.ts --out <output>`. Run the provider activity,
management authentication, type, privacy and structure checks before building.
The module observes existing HTTP/WS delivery taps; it retains bounded numeric
state and does not retain response text or install timers.

Create the runtime delta with the badge repository's
`python gateway_delta.py build <official-exe> <tested-candidate-exe> <output.ocxpatch> <version>`.
Validate an isolated compiled gateway with both terminal-only usage and
in-progress upstream usage. The former must not produce a live token numerator;
the latter must preserve cumulative counts and their observation timestamps.
Client output and tool events must remain unchanged. Verify reconstruction SHA.

The embedded manifest authenticates exact bytes relative to the trusted release
package; it is not a publisher signature. It rejects an unknown official build,
even if its displayed version is the same. Do not reuse this delta against a new
official release, downgrade a new release, or label text-length estimates as
reported tokens. Generate and validate a new delta for each supported base hash.

The installer preserves the original executable and never restarts the gateway.
Use the existing normal startup after installation. `Program Files` may require
Windows administrator authorization; do not grant broad directory permissions
or install a privileged background task to bypass that requirement.
