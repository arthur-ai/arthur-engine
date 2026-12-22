#!/usr/bin/env bash
# Static checks on what THIS repo owns. No VM, no network — runs in about a second, so CI
# can gate on it.
#
# This repo owns the deployable and nothing else. The queries, the runner, the Docker guard
# and the wall-clock bound are ai-detection-spec's osquery binding, vendored at a pinned ref;
# their regression suite is upstream's — `osquery/test/lint.sh`,
# `osquery/test/docker_states.sh` and the VM and container scenarios under `test/` at the
# vendored ref, run by upstream CI. Duplicating any of it here is how the two drift apart.
#
# So what is checked here is the seam: that nothing outside vendor/ implements discovery,
# that the built collector carries the vendored tree, and that the framing this repo owns
# is still in it.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
fail=0

# --- one implementation, and it is the vendored one --------------------------------------
# THE GUARD FOR THIS REPO'S LARGEST PAST MISTAKE. It carried a second, hand-written osquery
# implementation -- three .sql files and a runner reimplementing the Docker guard and the
# bound -- beside the vendored one. They diverged in the way that matters and nothing said
# so: the local query filtered to a list of known bundle ids while the deployed one
# enumerates, so the two answered different questions about the same Mac and both looked
# healthy. A second copy does not announce itself; it has to be forbidden.
python3 - "$ROOT" <<'ONE' || fail=1
import json, os, re, sys
root = sys.argv[1]
# THE TABLES ARE READ OFF THE VENDORED PACK, not listed here: a hand list covers only the
# tables someone remembered to name, and a vendor bump adds more. CTE names are declared
# `name AS (` and dropped. A pack this cannot read FAILS, rather than shrinking the scan.
pack_path = os.path.join("vendor", "ai-detection-spec", "dist", "ai-detection-spec.conf")
tables = set()
try:
    for q in json.load(open(os.path.join(root, pack_path)))["queries"].values():
        sql = q["query"]
        ctes = set(re.findall(r"\b([A-Za-z_][A-Za-z0-9_]*)\s+AS\s*\(", sql))
        tables |= set(re.findall(r"\b(?:FROM|JOIN)\s+([A-Za-z_][A-Za-z0-9_]*)", sql)) - ctes
except (OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
    print(f"FAIL: cannot read table names off {pack_path} ({exc!r}), so the plaintext-query "
          f"scan below would cover nothing. Re-vendor with tools/vendor-queries.sh.")
    sys.exit(1)
if not tables:
    print(f"FAIL: {pack_path} names no tables, so the plaintext-query scan would cover nothing.")
    sys.exit(1)
query_re = re.compile(r"\bFROM\s+(" + "|".join(sorted(map(re.escape, tables))) + r")\b")
# Documentation quotes SQL on purpose, and this file names osqueryi to forbid it. Neither
# is an implementation, so both are out of scope -- the scan covers what executes.
SKIP_DIRS = {".git", "vendor", "docs"}
SELF = os.path.join("test", "lint.sh")
bad = []
for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
    for fn in filenames:
        rel = os.path.relpath(os.path.join(dirpath, fn), root)
        if rel == SELF or rel.endswith(".md"):
            continue
        if fn.endswith(".sql"):
            bad.append(f"{rel}: a .sql file outside vendor/")
            continue
        try:
            text = open(os.path.join(dirpath, fn), encoding="utf-8").read()
        except (OSError, UnicodeDecodeError):
            continue
        # AN INVOCATION, NOT A MENTION, AND COMMENTS ARE MENTIONS. The pattern reads
        # `osqueryi --` as a call, which is also how prose spells it: a comment in
        # test/run-collector.sh explaining why it does NOT probe for osqueryi failed this
        # check. That is the same defect the interpreter guard below was fixed for, in the
        # other direction -- a checker that cannot tell code from prose about code reports
        # on the prose. A commented-out invocation does not run, so dropping comment lines
        # costs nothing; a trailing comment after real code still leaves the code scanned.
        code = "\n".join(l for l in text.splitlines()
                          if not l.strip().startswith(("#", "--")))
        # bin/discover is the only thing that runs queries, and it is vendored; anything
        # here that shells out to osqueryi directly is a second runner with its own guard,
        # its own bound and its own bugs. `.exe` and `@` are how PowerShell spells the call:
        # `osqueryi.exe --json`, or the arguments splatted.
        if re.search(r"osqueryi(?:\.exe)?[\"']?\s+(--|<|\$|@)", code):
            bad.append(f"{rel}: invokes osqueryi directly -- use the vendored bin/discover")
        # dist/collect.sh embeds bin/ and dist/ as base64, so real SQL never appears in it
        # as text. Plaintext here means someone pasted a query in beside the payload.
        if query_re.search(code):
            bad.append(f"{rel}: contains an osquery query in plaintext")
for b in sorted(set(bad)):
    print(f"FAIL: {b}")
if bad:
    print("       The only osquery implementation is vendor/ai-detection-spec/. "
          "Re-vendor with tools/vendor-queries.sh; do not write queries here.")
    sys.exit(1)
print("ok: no osquery implementation outside vendor/ai-detection-spec/")
ONE

# --- the shell this repo ships -----------------------------------------------------------
# dist/collect.sh is generated, which is exactly why it is syntax-checked: a template edit
# in tools/build-collector.py produces it unexamined, and bash reports a syntax error only
# when the Policy runs on a Mac.
for f in "$ROOT"/tools/vendor-queries.sh "$ROOT"/dist/collect.sh "$ROOT"/dist/collect-linux.sh \
         "$ROOT"/deploy/report-guest-attributes.sh "$ROOT"/deploy/report-ssm-inventory.sh; do
  bash -n "$f" || { echo "FAIL: bash syntax in ${f#$ROOT/}"; fail=1; }
done

# --- the PowerShell this repo ships -------------------------------------------------------
# dist/collect-windows.ps1 is generated too, and Windows PowerShell reports a syntax error
# only when a scheduled task runs it. ASCII, because Windows PowerShell 5.1 reads a script
# with no byte order mark as ANSI. Parsed by PowerShell's own parser where pwsh is installed,
# which a GitHub-hosted Ubuntu runner has; skipped by name where it is not.
_ps1=("$ROOT/dist/collect-windows.ps1" "$ROOT/test/run-collector.ps1")
for f in "${_ps1[@]}"; do
  [ -f "$f" ] || { echo "FAIL: ${f#$ROOT/} is missing"; fail=1; }
done
if LC_ALL=C grep -n $'[^\t -~]' "${_ps1[@]}"; then
  echo "FAIL: the PowerShell lines above are not ASCII"; fail=1
fi
if command -v pwsh >/dev/null; then
  _parse="$(mktemp "${TMPDIR:-/tmp}/lint-parse.XXXXXX")"
  printf '%s\n' '$bad = 0' \
    'foreach ($f in $args) {' \
    '  $errs = $null' \
    '  [void][System.Management.Automation.Language.Parser]::ParseFile($f, [ref]$null, [ref]$errs)' \
    '  foreach ($e in $errs) { "FAIL: ${f}:$($e.Extent.StartLineNumber): $($e.Message)"; $bad = 1 }' \
    '}' 'exit $bad' > "$_parse.ps1"
  if pwsh -NoProfile -NonInteractive -File "$_parse.ps1" "${_ps1[@]}"; then
    echo "PowerShell: ok, ${#_ps1[@]} files parse"
  else
    fail=1
  fi
  rm -f "$_parse" "$_parse.ps1"
else
  echo "SKIP: pwsh not found; ${#_ps1[@]} PowerShell files unparsed (brew install --cask powershell)"
fi

# --- the vendored tree is verbatim --------------------------------------------------------
# The ref stamp names a release; only this says the files still match it. A formatter
# reaching into vendor/ leaves the tag right and the bytes wrong, and tools/bundle.py is
# what BUILDS the deployable. Regenerate with tools/vendor-queries.sh.
if [ -f "$ROOT/vendor/ai-detection-spec/SHA256SUMS" ]; then
  if ( cd "$ROOT/vendor/ai-detection-spec" && shasum -a 256 --quiet --check SHA256SUMS >/dev/null 2>&1 ); then
    echo "vendor tree: ok, every file matches the manifest written when it was vendored"
  else
    echo "FAIL: a vendored file differs from the manifest:"
    # `|| true` because this file runs under `set -euo pipefail`: the failing shasum
    # propagates through the pipe, the subshell is a bare command in an else body, and
    # `set -e` would abort here -- taking the remediation line, `fail=1`, and every
    # remaining check in this file with it.
    ( cd "$ROOT/vendor/ai-detection-spec" && shasum -a 256 --check SHA256SUMS 2>&1 | grep -v ': OK$' | sed 's/^/      /' ) || true
    echo "      The tree must be verbatim. Restore it, or re-vendor to adopt the change."
    fail=1
  fi

  # AND THAT THE MANIFEST COVERS EVERY FILE. `shasum --check` reads the manifest, so a
  # file ADDED to the tree passes it by not being mentioned -- and the build packs bin/
  # and dist/ into dist/collect.sh, so an extra one there ships to every Mac.
  extra="$( cd "$ROOT/vendor/ai-detection-spec" && \
    comm -23 <(find . -type f ! -name VERSION ! -name SHA256SUMS | sort) \
             <(sed 's/^[0-9a-f]*  //' SHA256SUMS | sort) || true )"
  if [ -n "$extra" ]; then
    echo "FAIL: vendored file(s) the manifest does not list:"
    echo "$extra" | sed 's/^/      /'
    echo "      Re-vendor to adopt them, or delete them. bin/ and dist/ ship to every Mac."
    fail=1
  else
    echo "vendor tree: ok, the manifest lists every file present"
  fi
else
  echo "FAIL: vendor/ai-detection-spec/SHA256SUMS is missing; re-vendor to write it"
  fail=1
fi

# --- the vendored tree, and the deployable built around it -------------------------------
# Both can rot silently: a vendored tree edited by hand, and a dist/collect.sh built before
# the last vendor. Not conditional on vendor/ existing -- without it there is no discovery
# implementation in this repo at all, which is a failure and not a reason to skip.
[ -d "$ROOT/vendor/ai-detection-spec" ] || {
  echo "FAIL: no vendor/ai-detection-spec/ -- run tools/vendor-queries.sh <ref>"
  echo "lint: FAIL"; exit 1; }

# THE VENDORED TREE IS NOT WRITTEN TO, INCLUDING BY US. tools/vendor-queries.sh removes and
# rewrites vendor/ wholesale, so anything else that appears there is either a hand edit or a
# build artifact -- and one of each has now happened: build-collector.py imports the vendored
# bundler, Python dropped a __pycache__ beside it, and it was committed. A tracked file in a
# directory the vendor script deletes shows up as a deletion on every re-vendor.
if find "$ROOT/vendor" -name "__pycache__" -o -name "*.pyc" | grep -q .; then
  echo "FAIL: vendor/ carries a Python build artifact:"
  find "$ROOT/vendor" -name "__pycache__" -o -name "*.pyc" | sed "s|$ROOT/|      |"
  echo "      The build must not write into the vendored tree; see vendored_bundler()."
  fail=1
else
  echo "vendor tree: ok, no build artifacts written into it"
fi

python3 "$ROOT/tools/build-collector.py" --check || fail=1

python3 - "$ROOT" <<'VENDOR' || fail=1
import os, plistlib, re, subprocess, sys
root = sys.argv[1]
v = os.path.join(root, "vendor", "ai-detection-spec")

# The catalog is vendored FOR THE COLLECTOR and must never reach a Mac. The payload list is
# checked by build-collector.py; this checks the built artifact, which is what deploys.
# BOTH BUILDS, EVERY CHECK. They share a driver, but each is its own artifact on its own fleet,
# and a check run on one says nothing about the bytes in the other.
budgets = {}
for name in ("collect.sh", "collect-linux.sh"):
    built = os.path.join(root, "dist", name)
    if not os.path.exists(built):
        print(f"FAIL: dist/{name} is missing. Run tools/build-collector.py."); sys.exit(1)
    text = open(built).read()

    # THE ARTHUR HALF IS INSIDE THE PAYLOAD NOW, so a guard that greps dist/collect.sh for
    # `arthur1.` finds nothing -- and a guard that finds nothing either fails for the wrong
    # reason or passes vacuously. Both are worse than the scan they replaced. The driver is
    # read back out of the built artifact instead, which is the version of these checks that
    # asserts on what a Mac actually runs.
    driver = subprocess.run([sys.executable, os.path.join(root, "tools", "build-collector.py"),
                             "--driver-of", built],
                            capture_output=True, text=True)
    if driver.returncode != 0:
        print(f"FAIL: cannot read the driver out of dist/{name}: "
              f"{driver.stderr.strip()[:200]}"); sys.exit(1)
    driver = driver.stdout

    # Everything that EXECUTES on a Mac: upstream's wrapper plus our driver, with the base64
    # body left out. Scanning the body would be scanning an alphabet -- it can spell anything.
    _mark = "AI_DETECTION_SPEC_PAYLOAD_EOF"
    _head, _, _rest = text.partition(f"<<'{_mark}'\n")
    _, _, _tail = _rest.partition(f"\n{_mark}\n")
    shipped = _head + _tail + "\n" + driver

    # CODE, NOT THE PROSE ABOUT CODE. The guards below ask whether the collector still
    # WRITES `arthur1.` and `ERROR:oversize`, and the driver explains both at length in
    # comments -- so without stripping them, replacing the frame leaves the guard passing
    # on its own explanation.
    driver_code = "\n".join(l for l in driver.splitlines()
                            if not l.strip().startswith("#"))

    # BUILT BY THE VENDORED BUNDLER, NOT BY A SECOND COPY OF ONE. This repo carried its own
    # reproducible tar, base64 wrapping and extraction preamble until upstream shipped the
    # same thing at v0.6.0. Two implementations of one mechanism is the failure this repo is
    # organised around, and the local one is gone -- asserted, because it is exactly the kind
    # of thing that grows back the next time the bundler is inconvenient.
    if "GENERATED by osquery/tools/bundle.py from ai-detection-spec" not in text:
        print(f"FAIL: dist/{name} was not built by the vendored bundler. The extraction "
              "half is upstream's; see tools/build-collector.py."); sys.exit(1)
    bc = open(os.path.join(root, "tools", "build-collector.py")).read()
    for banned in ("gzip.compress", "b64encode"):
        if banned in bc:
            print(f"FAIL: tools/build-collector.py calls {banned} -- it is building its own "
                  f"payload again. The bundler is vendored; hand it a --driver."); sys.exit(1)
    # Behind build-collector.py's ENDPOINT_FILES, which admits payload files by name: no
    # catalog file is named anywhere in what deploys. dist/identifiers.sql and dist/projects.sql
    # are catalog-derived and admitted there by name; the --names guard below keeps the first
    # unread.
    for forbidden in ("catalog.yaml", "routes.yaml", "catalog.json", "catalog/"):
        if forbidden in text:
            print(f"FAIL: dist/{name} mentions {forbidden!r} -- the endpoint holds no "
                  f"catalog. See docs/architecture.md."); sys.exit(1)
    if text.count(_mark) != 2:
        print(f"FAIL: dist/{name} has a nested payload marker -- it may be embedding a "
              "previous copy of itself"); sys.exit(1)

    # THE WRAPPER NAMES THE EXTRACTED TREE AND THE DRIVER READS THAT NAME. Upstream chooses
    # it, so a bump can rename it, and a driver reading any other finds it unset and exits 1
    # on every endpoint. Read off the wrapper, so the invocations below are found by the name
    # the wrapper actually sets.
    rootm = re.search(r'^([A-Z_]+)="\$work" "\$work/driver"', _tail, re.M)
    if not rootm:
        print(f"FAIL: dist/{name}: cannot find where the wrapper runs the driver, so nothing "
              f"below can tell which variable names the extracted tree."); sys.exit(1)
    root_var = rootm.group(1)
    if f'"${root_var}/' not in driver_code:
        print(f"FAIL: dist/{name}: the wrapper sets {root_var}, and the driver never reads it. "
              f"Upstream renamed it; follow the rename in tools/build-collector.py's DRIVER."); sys.exit(1)

    # THE COLLECTOR CALLS A VENDORED PROGRAM, AND UPSTREAM MAY DROP A FLAG -- a bump would
    # then ship a collector whose only real work exits 1 on every Mac. Every flag the
    # collector passes must still be one discover accepts.
    disc = open(os.path.join(v, "bin", "discover")).read()
    accepted = set(re.findall(r"^\s*(--[a-z-]+)\)", disc, re.M))
    accepted |= set(re.findall(r"\|(--[a-z-]+)\)", disc))
    # The invocation only -- to its last continued line. A fixed-size window instead read the
    # comments that follow, and the prose there names --framed to explain why it is gone.
    # EVERY invocation in the driver's code -- the scan and the JSON check both call it -- each
    # read to its last continued line.
    cmd = []
    for at in [m.start() for m in re.finditer(re.escape(f'"${root_var}/bin/discover"'),
                                              driver_code)]:
        for line in driver_code[at:].splitlines():
            cmd.append(line)
            if not line.rstrip().endswith("\\"):
                break
    called = set(re.findall(r"--[a-z-]+", "\n".join(cmd)))
    # A CHECK THAT FINDS NO CALL CHECKS NOTHING. The driver scans with --write and checks the
    # result with --cache; if either is not found, the way the driver calls discover changed
    # and the comparison below would pass with nothing in it.
    if not {"--write", "--cache"} <= called:
        print(f"FAIL: dist/{name}: found discover called with {sorted(called)}, expected "
              f"--write and --cache. The driver's invocation changed; update this guard to "
              f"find it."); sys.exit(1)
    gone = sorted(called - accepted)
    if gone:
        print(f"FAIL: dist/{name} passes {gone} to bin/discover, which no longer accepts "
              f"it. The vendored runner changed; see tools/build-collector.py."); sys.exit(1)
    print(f"collector: ok, dist/{name} calls discover with {sorted(called)}, all still accepted")

    # MATCHING STAYS OFF THE DEVICE, BUT FOR THE PROJECTS BRANCH. The bundle carries
    # dist/identifiers.sql for `bin/discover --names`, and the collector never passes it;
    # docs/architecture.md says why the projects branch alone is admitted.
    if re.search(r"--names\b", driver_code):
        print(f"FAIL: dist/{name} passes --names to bin/discover, which matches on the "
              "endpoint. The endpoint enumerates; matching happens off the machine. See "
              "docs/architecture.md."); sys.exit(1)
    print("collector: ok, never asks discover to match on the endpoint (no --names)")

    # Framing is this tree's job and this is the only implementation of it. Dropping the
    # step would leave the attribute empty, which reads as a Mac with nothing on it.
    if "arthur1." not in driver_code:
        print(f"FAIL: dist/{name} writes no arthur1. value -- bin/discover no longer "
              "frames, so this repo must. See tools/build-collector.py."); sys.exit(1)
    # THE COLD-DOCKER PING BOUND. A scheduled scan is always the cold case, and too short a
    # ping reports `unhealthy:000` against a healthy daemon -- silent, exit 0, and it looks
    # fine to anyone checking by hand, because checking warms the daemon. Asserted because
    # reverting to the default would be invisible again.
    m = re.search(r'DOCKER_PING_TIMEOUT="\$\{DOCKER_PING_TIMEOUT:-([0-9]+)\}"', driver)
    if not m:
        print(f"FAIL: dist/{name} does not set DOCKER_PING_TIMEOUT -- container-scan's "
              "default times out on a cold Docker Desktop, so a scheduled scan reports "
              "unhealthy:000 against a healthy daemon. See tools/build-collector.py."); sys.exit(1)
    ours = int(m.group(1))
    if ours < 10:
        print(f"FAIL: dist/{name} sets DOCKER_PING_TIMEOUT={ours}s. A cold Docker "
              f"Desktop was measured at 1.69s and a wedged engine answers 500 at about 10s; "
              f"below 10 the branch cannot tell those apart from a dead socket."); sys.exit(1)
    # AND IT MUST STAY AN OVERRIDE. Upstream moved this default 1 -> 8 in v0.4.0 and could
    # move it past ours, at which point the export lowers the bound rather than raising it.
    vend = open(os.path.join(v, "bin", "container-scan")).read()
    vm = re.search(r'TIMEOUT="\$\{DOCKER_PING_TIMEOUT:-([0-9]+)\}"', vend)
    if vm and ours < int(vm.group(1)):
        print(f"FAIL: dist/{name} sets DOCKER_PING_TIMEOUT={ours}s, BELOW the vendored "
              f"container-scan's own default of {vm.group(1)}s. The export now lowers the "
              f"bound instead of raising it. See tools/build-collector.py."); sys.exit(1)
    print(f"ping bound: ok, collector {ours}s >= vendored default "
          f"{vm.group(1) if vm else '?'}s and >= the 10s wedged-engine floor")

    # NO INTERPRETER ON THE ENDPOINT. The framing step was `python3 -c` and python3 is not
    # part of macOS -- /usr/bin/python3 is a shim for the active developer directory, so a Mac
    # without Command Line Tools ran the collector, wrote nothing, and reported `no-cache`:
    # the same value a Mac with no AI tools reports. The fleet's largest blind spot looked
    # like a clean result. Framing is gzip and base64, stock on macOS and Linux, and the JSON
    # check is the vendored runner's `--cache`, so the dependency is gone; this keeps it gone, because reaching for an interpreter is the obvious way to
    # write the next feature here and the failure it reintroduces is silent.
    interp = re.search(r"(?:^|[|;&(]\s*)(python3?|/usr/bin/python3|ruby|perl|osascript)\b[^\n]*",
                       shipped, re.M)
    if interp:
        print(f"FAIL: dist/{name} invokes an interpreter ({interp.group(1)}). The endpoint "
              f"runs on a stock machine -- python3 needs Command Line Tools on a Mac, whose "
              f"absence is silent. Use gzip/base64 and `discover --cache`. See "
              f"tools/build-collector.py."); sys.exit(1)
    print("collector: ok, no interpreter in the collector's own code")

    # WHAT THE PAYLOAD NEEDS IS NOT WHAT THE WRAPPER NEEDS, AND THE DOCS MUST SAY SO. The
    # guard above checks this repo's code. It passed while bin/discover called python3 in
    # seven places and container-scan in three -- all of them shipped inside the very file
    # being checked -- and a "needs only osquery" claim went out on the strength of it. On a
    # Mac without Command Line Tools /usr/bin/python3 is a dead shim, so that claim sent an
    # operator looking anywhere but at the cause. Derive the prerequisite from the payload
    # instead of restating it, and fail when the runbook and the bytes disagree.
    # INVOCATIONS, NOT MENTIONS. Counting any occurrence of the word counts COMMENTS, so a
    # payload whose comments discuss python3 reads as one that requires it. A check that
    # cannot tell code from prose about code reports the wrong state confidently.
    def _interp(path):
        hits = []
        for line in open(path):
            s = line.strip()
            if s.startswith("#") or s.startswith("--") or not s:
                continue            # shell comment, SQL comment, blank
            if re.search(r"(?:^|[|;&(`]|\$\(|\s)(python3?|jq|perl|ruby|node|deno)\b", line):
                hits.append(s[:60])
        return hits
    needs = [h for f in ("bin/discover", "bin/container-scan")
             for h in _interp(os.path.join(v, f))]
    # EVERY RUNBOOK THAT STATES A PREREQUISITE, held to the payload it deploys.
    for doc in ("jamf-pro.md", "gce.md", "ec2.md"):
        runbook = open(os.path.join(root, "docs", "mdm", doc)).read()
        claims_none = re.search(r"no interpreter", runbook, re.I) is not None
        lists_python = "| python3 3.7+ |" in runbook
        if needs and (claims_none or not lists_python):
            print(f"FAIL: the vendored payload invokes python3, but docs/mdm/{doc} does "
                  f"not list it as a prerequisite. The endpoint needs what the payload needs, "
                  f"not what the wrapper needs."); sys.exit(1)
        if not needs and lists_python:
            print(f"FAIL: docs/mdm/{doc} lists python3 as a prerequisite, but nothing in "
                  f"the payload invokes it any more. Drop the row."); sys.exit(1)
    print(f"prereqs: ok, payload {'needs' if needs else 'does not need'} python3 and every "
          f"runbook agrees")

    # An oversize payload must write a REASON, not nothing and not a truncated value. The
    # cap is a property of the reporting channel, so it is this repo's to enforce.
    # THE BUDGET MAY NOT EXCEED COMPUTE ENGINE'S CAP. A guest attribute refuses a value over
    # 262,144 bytes (measured 2026-10-03); above it GCE's failure would fire before ours.
    capm = re.search(r"^CAP=([0-9]+)$", driver_code, re.M)
    if not capm or int(capm.group(1)) > 262144:
        print(f"FAIL: dist/{name} sets CAP={capm.group(1) if capm else '(none)'}; a Compute "
              f"Engine guest attribute refuses a value over 262,144 bytes, so ERROR:oversize "
              f"must fire at or below that."); sys.exit(1)
    budgets[name] = capm.group(1)
    if "ERROR:oversize" not in driver_code:
        print(f"FAIL: dist/{name} does not report ERROR:oversize -- an attribute that is "
              "absent, empty or stale reads as a Mac with no AI tools on it."); sys.exit(1)

# THE WINDOWS BUILD IS POWERSHELL AROUND A POWERSHELL RUNNER, so the checks above, which read
# shell, do not read it. The same questions, asked of what it is. Its payload is plain text
# in comment lines, so the whole file is read where the shell builds' base64 is skipped.
name = "collect-windows.ps1"
built = os.path.join(root, "dist", name)
if not os.path.exists(built):
    print(f"FAIL: dist/{name} is missing. Run tools/build-collector.py."); sys.exit(1)
text = open(built).read()
driver = subprocess.run([sys.executable, os.path.join(root, "tools", "build-collector.py"),
                         "--driver-of", built], capture_output=True, text=True)
if driver.returncode != 0:
    print(f"FAIL: cannot read the driver out of dist/{name}: "
          f"{driver.stderr.strip()[:200]}"); sys.exit(1)
driver_code = "\n".join(l for l in driver.stdout.splitlines() if not l.strip().startswith("#"))

if "GENERATED by osquery/tools/bundle.py from ai-detection-spec" not in text:
    print(f"FAIL: dist/{name} was not built by the vendored bundler. The extraction half is "
          "upstream's; see tools/build-collector.py."); sys.exit(1)
for forbidden in ("agents.yaml", "routes.yaml", "catalog.json", "catalog/"):
    if forbidden in text:
        print(f"FAIL: dist/{name} mentions {forbidden!r} -- the endpoint holds no catalog. "
              f"See docs/architecture.md."); sys.exit(1)
_mark = "\n# AI_DETECTION_SPEC_PAYLOAD_EOF\n"
if text.count(_mark) != 1:
    print(f"FAIL: dist/{name} has {text.count(_mark)} payload markers, not one -- it may be "
          "embedding a previous copy of itself"); sys.exit(1)
# THE BARE TOKEN, AS ABOVE: the wrapper names it once and the payload opens with it once. A
# copy of this file packed as a member has every line prefixed, so the marker line above
# would still count one; the token would count four.
if text.count("AI_DETECTION_SPEC_PAYLOAD_EOF") != 2:
    print(f"FAIL: dist/{name} names the payload marker "
          f"{text.count('AI_DETECTION_SPEC_PAYLOAD_EOF')} times, not twice -- it may be "
          "embedding a previous copy of itself"); sys.exit(1)
wrapper_code = "\n".join(l for l in text.partition(_mark)[0].splitlines()
                         if not l.strip().startswith("#"))

# THE WRAPPER NAMES THE EXTRACTED TREE AND THE DRIVER READS THAT NAME, as above: read off the
# wrapper, because upstream chooses it and a bump can rename it.
rootm = re.search(r"^\s*\$env:([A-Z_]+) = \$work$", wrapper_code, re.M)
if not rootm:
    print(f"FAIL: dist/{name}: cannot find where the wrapper names the extracted tree for the "
          f"driver, so nothing below can tell which variable the driver must read."); sys.exit(1)
root_var = rootm.group(1)
if f"$env:{root_var}" not in driver_code:
    print(f"FAIL: dist/{name}: the wrapper sets {root_var}, and the driver never reads it. "
          f"Upstream renamed it; follow the rename in tools/build-collector.py's DRIVER_PS."); sys.exit(1)

# EVERY FLAG THE DRIVER PASSES MUST STILL BE ONE THE VENDORED RUNNER ACCEPTS, as above. The
# Windows runner lists what it takes in one place, and refuses everything else by name.
disc = open(os.path.join(v, "bin", "discover.ps1")).read()
am = re.search(r"@\(((?:'-[a-z]+'(?:, )?)+)\) -notcontains \$flag", disc)
if not am:
    print("FAIL: cannot read which flags the vendored bin/discover.ps1 accepts, so the check "
          "that the driver's flags are still accepted would pass with nothing in it."); sys.exit(1)
accepted = {"-" + f for f in re.findall(r"'(-[a-z]+)'", am.group(1))}
# EVERY invocation, each read to its last continued line: PowerShell continues one with a
# backtick, and a flag on the next line is still a flag passed.
called = set()
_lines = driver_code.splitlines()
for _i, line in enumerate(_lines):
    if "& $discover" not in line:
        continue
    called |= set(re.findall(r"--[a-z-]+", line))
    while _lines[_i].rstrip().endswith("`") and _i + 1 < len(_lines):
        _i += 1
        called |= set(re.findall(r"--[a-z-]+", _lines[_i]))
if not {"--write", "--cache"} <= called:
    print(f"FAIL: dist/{name}: found discover.ps1 called with {sorted(called)}, expected --write "
          f"and --cache. The driver's invocation changed; update this guard to find it."); sys.exit(1)
gone = sorted(called - accepted)
if gone:
    print(f"FAIL: dist/{name} passes {gone} to bin/discover.ps1, which does not accept it. "
          f"The vendored runner changed; see tools/build-collector.py."); sys.exit(1)
print(f"collector: ok, dist/{name} calls discover.ps1 with {sorted(called)}, all still accepted")

# MATCHING STAYS OFF THE DEVICE AND NO INTERPRETER RUNS ON IT, as above. The Windows runner
# has no --names today, and the flag check would refuse one; said here too, because the rule
# is this tree's and not the runner's. A stock Windows has no python, perl or ruby, and a
# collector that reached for one would write nothing there and look like a clean machine.
if re.search(r"--names\b", driver_code):
    print(f"FAIL: dist/{name} passes --names to bin/discover.ps1, which would match on the "
          "endpoint. The endpoint enumerates; matching happens off the machine."); sys.exit(1)
interp = re.search(r"(?:^\s*|[|;&({=]\s*|&\s*['\"]?|Start-Process\s+(?:-FilePath\s+)?['\"]?)"
                   r"(python3?|py|ruby|perl|node|bash|wsl)(?:\.exe)?\b[^\n]*",
                   wrapper_code + "\n" + driver_code, re.M | re.I)
if interp:
    print(f"FAIL: dist/{name} invokes an interpreter ({interp.group(1)}). The endpoint is a "
          f"stock Windows machine, which has none. See tools/build-collector.py."); sys.exit(1)
print(f"collector: ok, dist/{name} never matches on the endpoint and runs no interpreter")

# THE DRIVER RUNS WHERE THE VENDORED RUNNER DOES, AND UNDER ITS RULE. Where AppLocker or WDAC
# is enforced an unsigned script runs in ConstrainedLanguage mode: cmdlets and a short list
# of core types. Upstream holds its runner and wrapper to that; this holds the half this
# tree writes. A deny-list of what someone reaches for, not of every type there is.
reach = re.search(r"\b(?:Add-Type|New-Object|Invoke-Expression)\b"
                  r"|\[(?:System|IO|Text|Net|Reflection|Diagnostics)\.[\w.]+\]"
                  r"|\[(?:Convert|Console|Math|Environment|Activator|scriptblock|type|pscustomobject)\]",
                  driver_code, re.I)
if reach:
    print(f"FAIL: dist/{name}: the driver reaches for {reach.group(0)}, which ConstrainedLanguage "
          f"mode refuses or restricts, so the collector could stop wherever AppLocker or WDAC is "
          f"enforced. See tools/build-collector.py's DRIVER_PS."); sys.exit(1)
print(f"collector: ok, the driver in dist/{name} keeps to cmdlets and core types")

# THE WINDOWS DRIVER FRAMES TOO, AND UNDER THE SAME CAP. A carrier that reads a Windows
# machine (GravityZone) reads inventory.ea, as Jamf reads a Mac's. Without the frame its
# command finds no file, which reads as a machine whose collector never ran; without the
# reason, an oversize payload would be cut by the carrier rather than named.
if "arthur1." not in driver_code or "ERROR:oversize:" not in driver_code:
    print(f"FAIL: dist/{name}: the driver writes no arthur1. frame or no ERROR:oversize reason. "
          f"See tools/build-collector.py's DRIVER_PS."); sys.exit(1)
wcap = re.search(r"\$cap = (\d+)", driver_code)
if not wcap or int(wcap.group(1)) != 262144:
    print(f"FAIL: dist/{name}: the driver's frame cap is "
          f"{wcap.group(1) if wcap else 'missing'}, not the 262144 bytes DRIVER uses."); sys.exit(1)
if not re.search(r"tar\.exe'\) -c -z --format raw", driver_code) or "-encodehex" not in driver_code:
    print(f"FAIL: dist/{name}: the frame is not gzip by tar.exe's raw format and base64 by "
          f"certutil.exe, the two programs a stock Windows has for them."); sys.exit(1)
print(f"frame: ok, dist/{name} writes arthur1. or ERROR:oversize under the 262144-byte cap")

# A vendored ref pinned to a bare commit is legitimate but provisional, and saying so out
# loud is the only thing that stops it becoming permanent by inattention.
version = os.path.join(v, "VERSION")
if not os.path.exists(version):
    print("FAIL: vendor/ai-detection-spec/VERSION missing. Run tools/vendor-queries.sh.")
    sys.exit(1)
info = dict(l.split(None, 1) for l in open(version).read().splitlines() if l.strip())
print(f"vendor: ok, ref {info.get('ref','?').strip()} ({info.get('kind','?').strip()})")
if "PROVISIONAL" in info.get("kind", ""):
    print("        note: pinned to a commit, not a tag. Pin a tag once one carries this.")

for f in ("deploy/com.arthur.ai-discovery.plist",):
    path = os.path.join(root, f)
    with open(path, "rb") as fh:
        d = plistlib.load(fh)
    argv = d["ProgramArguments"]
    if not argv[0].endswith("collect.sh"):
        print(f"FAIL: {f} does not run the built collector: {argv}"); sys.exit(1)
    if not d.get("RunAtLoad"):
        print(f"FAIL: {f} RunAtLoad is false; a fresh Mac reports nothing until the first "
              f"interval elapses"); sys.exit(1)
    print(f"plist: ok, {os.path.basename(f)} -> {argv[0].split('/')[-1]}")

# --- the Compute Engine carrier: the units, and the reporter they run ---------------------
import configparser
def unit(name):
    c = configparser.ConfigParser(strict=False, interpolation=None)
    c.optionxform = str
    if not c.read(os.path.join(root, "deploy", name)):
        print(f"FAIL: deploy/{name} is missing"); sys.exit(1)
    return c
svc, tmr = unit("arthur-ai-discovery.service"), unit("arthur-ai-discovery.timer")
exec_start = svc.get("Service", "ExecStart", fallback="")
if svc.get("Service", "Type", fallback="") != "oneshot" or \
        not exec_start.endswith("/report-guest-attributes.sh"):
    print(f"FAIL: deploy/arthur-ai-discovery.service must be Type=oneshot running the reporter, "
          f"got ExecStart={exec_start!r}"); sys.exit(1)
if svc.has_option("Service", "User") or svc.has_option("Service", "Group"):
    print("FAIL: the service must run as root -- some branches read other users' homes"); sys.exit(1)
# OnBootSec is RunAtLoad's job here: without it a new VM reports nothing for its first hour.
for key in ("OnBootSec", "OnUnitActiveSec"):
    if not tmr.get("Timer", key, fallback=""):
        print(f"FAIL: deploy/arthur-ai-discovery.timer has no {key}"); sys.exit(1)
if tmr.get("Install", "WantedBy", fallback="") != "timers.target":
    print("FAIL: deploy/arthur-ai-discovery.timer is not WantedBy=timers.target, so enabling "
          "it does not start it at boot"); sys.exit(1)

# ONE INSTALL LAYOUT. The unit runs the reporter from one directory and the reporter runs the
# collector from its default path; if they disagree, every VM fails its first run.
rep = open(os.path.join(root, "deploy", "report-guest-attributes.sh")).read()
m = re.search(r'COLLECT="\$\{ARTHUR_COLLECT:-([^}]+)\}"', rep)
if not m or os.path.dirname(m.group(1)) != os.path.dirname(exec_start) \
        or os.path.basename(m.group(1)) != "collect-linux.sh":
    print(f"FAIL: the reporter runs {m.group(1) if m else '(no default)'} but the unit runs "
          f"{exec_start}; install both from one directory, collect-linux.sh beside the reporter")
    sys.exit(1)
# The reporter runs on the endpoint, so it is held to the collector's rule: no interpreter.
rep_code = "\n".join(l for l in rep.splitlines() if not l.strip().startswith("#"))
interp = re.search(r"(?:^|[|;&(`]|\$\(|\s)(python3?|perl|ruby|node|jq)\b", rep_code, re.M)
if interp:
    print(f"FAIL: deploy/report-guest-attributes.sh invokes {interp.group(1)}; it runs on the "
          f"endpoint and may use only what the collector may."); sys.exit(1)
# THE REPORTER NAMES `osquery=absent` FROM UPSTREAM'S OWN MESSAGE, rather than repeating its
# search for osqueryi. If the vendored runner stops printing it, the token silently never fires.
runner = "\n".join(l for l in open(os.path.join(v, "bin", "discover")).read().splitlines()
                   if not l.strip().startswith("#"))
if "no osqueryi found" in rep_code and "no osqueryi found" not in runner:
    print("FAIL: deploy/report-guest-attributes.sh keys `osquery=absent` on \"no osqueryi "
          "found\", which the vendored bin/discover no longer prints."); sys.exit(1)
print(f"carrier: ok, timer -> {exec_start.split('/')[-1]} -> {m.group(1).split('/')[-1]}; "
      f"no interpreter; upstream still prints the osquery diagnosis")

# --- the EC2 carrier: a drop-in on the same unit, and the reporter it runs ----------------
# THE DROP-IN REPLACES ExecStart, NEVER ADDS ONE. A oneshot runs every ExecStart in turn, so
# without the empty assignment an EC2 instance would also run the guest-attribute reporter,
# fail it on every run, and fail the unit.
drop = os.path.join(root, "deploy", "arthur-ai-discovery.service.d", "ec2.conf")
starts = [l.split("=", 1)[1].strip() for l in open(drop).read().splitlines()
          if l.strip().startswith("ExecStart=")]
if len(starts) != 2 or starts[0] != "" or not starts[1].endswith("/report-ssm-inventory.sh") \
        or os.path.dirname(starts[1]) != os.path.dirname(exec_start):
    print(f"FAIL: deploy/arthur-ai-discovery.service.d/ec2.conf must clear ExecStart and then "
          f"run report-ssm-inventory.sh from {os.path.dirname(exec_start)}, got {starts}")
    sys.exit(1)
ssm = open(os.path.join(root, "deploy", "report-ssm-inventory.sh")).read()
ssm_code = "\n".join(l for l in ssm.splitlines() if not l.strip().startswith("#"))
m2 = re.search(r'COLLECT="\$\{ARTHUR_COLLECT:-([^}]+)\}"', ssm)
if not m2 or m2.group(1) != m.group(1):
    print(f"FAIL: deploy/report-ssm-inventory.sh runs {m2.group(1) if m2 else '(no default)'}, "
          f"not {m.group(1)} beside it"); sys.exit(1)
interp = re.search(r"(?:^|[|;&(`]|\$\(|\s)(python3?|perl|ruby|node|jq)\b", ssm_code, re.M)
if interp:
    print(f"FAIL: deploy/report-ssm-inventory.sh invokes {interp.group(1)}; it runs on the "
          f"endpoint and may use only what the collector may."); sys.exit(1)
if "no osqueryi found" in ssm_code and "no osqueryi found" not in runner:
    print("FAIL: deploy/report-ssm-inventory.sh keys `osquery=absent` on \"no osqueryi "
          "found\", which the vendored bin/discover no longer prints."); sys.exit(1)

# A PART MAY NOT EXCEED SSM'S CAP ON ONE VALUE. SSM's API refuses a custom inventory value
# over 4,096 characters, and the refusal reaches only the agent's log, never the reporter.
part = re.search(r"^PART=([0-9]+)$", ssm, re.M)
if not part or not 0 < int(part.group(1)) <= 4096:
    print(f"FAIL: deploy/report-ssm-inventory.sh sets PART={part.group(1) if part else '(none)'}; "
          f"an SSM custom inventory value holds at most 4,096 characters."); sys.exit(1)

# THE WIRE FORMAT IS WRITTEN HERE AND READ IN THE ML ENGINE. A type name or attribute renamed
# on one side only leaves every instance reading as never-reported.
client = os.path.join(root, "..", "..", "ml-engine", "src", "ml_engine", "discovery",
                      "cloud", "ec2", "client.py")
if os.path.exists(client):
    reader = open(client).read()
    const = lambda name: (re.search(rf'^{name} = "?([^"\n]+)"?$', reader, re.M) or [None, None])[1]
    written_type = (re.search(r'^TYPE_NAME="([^"]+)"$', ssm, re.M) or [None, None])[1]
    if const("TYPE_NAME") != written_type:
        print(f"FAIL: the reporter writes {written_type} but the ML Engine reads "
              f"{const('TYPE_NAME')}"); sys.exit(1)
    for attr in ("KEY", "PART", "PARTS", "SHA256", "VALUE"):
        if f'"{const(attr)}":' not in ssm_code:
            print(f"FAIL: the ML Engine reads attribute {const(attr)!r}, which the reporter "
                  f"does not write"); sys.exit(1)
    if const("MAX_VALUE_LENGTH") != budgets["collect-linux.sh"]:
        print(f"FAIL: the ML Engine refuses values over {const('MAX_VALUE_LENGTH')} "
              f"characters, but the Linux collector's budget is "
              f"{budgets['collect-linux.sh']}"); sys.exit(1)
    # The reader refuses more parts than its own part size cuts the budget into, so a
    # smaller PART here would make values it refuses.
    if const("PART_LENGTH") != part.group(1):
        print(f"FAIL: the reporter cuts parts of {part.group(1)} characters, but the ML "
              f"Engine expects parts of {const('PART_LENGTH')} and refuses more of them "
              f"than that size makes"); sys.exit(1)
    wire = "the ML Engine reads the same type, attributes, part size and budget"
else:
    wire = "the ML Engine's reader is not in this checkout"
print(f"carrier: ok, ec2.conf -> {starts[1].split('/')[-1]}; no interpreter; parts of "
      f"{part.group(1)}; {wire}")

# --- the OS policy that installs the carrier ------------------------------------------------
# THE POLICY INSTALLS EACH FILE WHERE IT IS RUN. The unit runs the reporter from ExecStart, the
# reporter runs the collector from its default, and systemd loads the units by name; a policy
# that drops one elsewhere is a VM that fails its first run while the policy reads compliant.
# AND IT NAMES EACH FILE BY ITS URL IN THIS TREE AT COMMIT, which is how render-os-policy.sh and
# deploy/terraform/ find the bytes to pin. A URL outside the tree has no checksum to pin it to.
import hashlib, subprocess
POLICY = os.path.join("deploy", "arthur-ai-discovery.os-policy.yaml")
pol = open(os.path.join(root, POLICY)).read()
PREFIX = "https://raw.githubusercontent.com/arthur-ai/arthur-engine/COMMIT/integrations/endpoint-ai-discovery/"
installs = dict((uri.removeprefix(PREFIX), path) for path, uri in
                re.findall(r"^\s+path: (\S+)\n(?:[^\n]*\n){1,6}?\s+uri: (\S+)$", pol, re.M))
want = {
    "dist/collect-linux.sh": m.group(1),
    "deploy/report-guest-attributes.sh": exec_start,
    "deploy/arthur-ai-discovery.service": "/etc/systemd/system/arthur-ai-discovery.service",
    "deploy/arthur-ai-discovery.timer": "/etc/systemd/system/arthur-ai-discovery.timer",
}
if installs != want:
    for src in sorted(set(installs) | set(want)):
        if installs.get(src) != want.get(src):
            print(f"FAIL: {POLICY} installs {src} at {installs.get(src)}, but it is run from "
                  f"{want.get(src)}")
    print(f"      Each file comes from {PREFIX}<its path here> and lands where the unit, the "
          f"reporter or systemd looks for it.")
    sys.exit(1)
print(f"os policy: ok, {len(installs)} files from this tree, each installed where it is run")

# THE RENDERED POLICY PINS EACH FILE TO ITS OWN BYTES. Rendered at HEAD, every checksum must be
# the sha256 of the file its URL names: a script that paired a URL with the wrong file's checksum
# ships a policy every VM refuses. Compared with the working tree only where it matches HEAD.
committed = subprocess.run(["git", "-C", root, "cat-file", "-e", f"HEAD:./{POLICY}"],
                           capture_output=True).returncode == 0
if not committed:
    print(f"render: skipped, {POLICY} is not committed yet and the renderer reads HEAD")
else:
    r = subprocess.run([os.path.join(root, "tools", "render-os-policy.sh"), "HEAD"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"FAIL: tools/render-os-policy.sh HEAD exited {r.returncode}: {r.stderr.strip()}"); sys.exit(1)
    if re.search(r"/COMMIT/|SHA256_[A-Z]", r.stdout):
        print("FAIL: tools/render-os-policy.sh left a placeholder in the policy"); sys.exit(1)
    # The whole URL, not its tail: a URL that is wrong before the path still ends in it.
    head = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    at_head = PREFIX.replace("/COMMIT/", f"/{head}/")
    pinned = re.findall(r"uri: (\S+)\n\s+sha256Checksum: ([0-9a-f]{64})$", r.stdout, re.M)
    if sorted(uri for uri, _ in pinned) != sorted(at_head + src for src in want):
        print(f"FAIL: the rendered policy pins {sorted(uri for uri, _ in pinned)}, not the four "
              f"files {POLICY} names at {at_head}"); sys.exit(1)
    pinned = [(uri.removeprefix(at_head), sha) for uri, sha in pinned]
    compared = 0
    for src, sha in pinned:
        if subprocess.run(["git", "-C", root, "diff", "--quiet", "HEAD", "--", src]).returncode != 0:
            continue
        compared += 1
        if hashlib.sha256(open(os.path.join(root, src), "rb").read()).hexdigest() != sha:
            print(f"FAIL: the rendered policy pins {src} to {sha}, which is not its sha256"); sys.exit(1)
    print(f"render: ok, HEAD's policy pins each file to its own sha256 "
          f"({compared} of {len(pinned)} compared; the rest differ from HEAD in this tree)"
          if compared < len(pinned) else
          f"render: ok, HEAD's policy pins each of {len(pinned)} files to its own sha256")

# --- the EC2 template that installs the carrier ---------------------------------------------
# THE INSTALL SCRIPT IS POSIX sh. The document's aws:runShellScript step runs it with sh, which
# is dash on Ubuntu, and a bashism there fails every run on those instances while Amazon Linux,
# where sh is bash, passes: `set -o pipefail` fails there with `Illegal option -o pipefail`.
import shutil
TEMPLATE = os.path.join("deploy", "arthur-ai-discovery.cfn.yaml")
tpl = open(os.path.join(root, TEMPLATE)).read()
blocks = re.findall(r"^( *)runCommand:\n\1  - \|\n((?:\1    .*\n|\n)+)", tpl, re.M)
if len(blocks) != 1:
    print(f"FAIL: {TEMPLATE} must hold one runCommand block scalar, the install script; found "
          f"{len(blocks)}"); sys.exit(1)
indent, body = blocks[0]
script = "".join(l[len(indent) + 4:] + "\n" for l in body.rstrip("\n").split("\n"))
if not script.startswith("# arthur-ai-discovery-install.sh\n"):
    print(f"FAIL: {TEMPLATE}'s runCommand does not start with `# arthur-ai-discovery-install.sh`"); sys.exit(1)
bashism = re.search(r"pipefail|\[\[|\bfunction\b|<<<|\$\{[^}]*//|^\s*source\b", script, re.M)
if bashism:
    print(f"FAIL: the template's install script uses {bashism.group(0)!r}, which dash refuses; "
          f"aws:runShellScript runs it with sh, which is dash on Ubuntu"); sys.exit(1)
if shutil.which("dash"):
    r = subprocess.run(["dash", "-n"], input=script, text=True, capture_output=True)
    if r.returncode != 0:
        print(f"FAIL: dash -n refuses the template's install script: {r.stderr.strip()}"); sys.exit(1)
    checked = "and dash -n accepts it"
else:
    checked = "dash -n skipped, no dash here"

# EACH FETCH INSTALLS ITS FILE WHERE IT IS RUN, from its path in this tree. The drop-in runs the
# reporter, the reporter runs the collector from its default, and systemd loads the units and
# the drop-in by name; a file landing elsewhere is an instance whose association reads Success
# and whose first run fails. One fetch per line, in the shape the renderer pins.
fetches = re.findall(r"^\s*fetch (\S+) (\S+) ([0-7]+) (SHA256_[A-Z]+)$", script, re.M)
if len(re.findall(r"^\s*fetch ", script, re.M)) != len(fetches) or \
        len({p for *_, p in fetches}) != len(fetches):
    print("FAIL: each fetch in the install script must be one line, `fetch SOURCE DESTINATION "
          "MODE SHA256_NAME`, with a placeholder of its own, or the renderer cannot pin it"); sys.exit(1)
fetched = {src: (dest, mode) for src, dest, mode, _ in fetches}
UNITS = "/etc/systemd/system"
want_ec2 = {
    "dist/collect-linux.sh": (m.group(1), "755"),
    "deploy/report-ssm-inventory.sh": (starts[1], "755"),
    "deploy/arthur-ai-discovery.service": (f"{UNITS}/arthur-ai-discovery.service", "644"),
    "deploy/arthur-ai-discovery.timer": (f"{UNITS}/arthur-ai-discovery.timer", "644"),
    "deploy/arthur-ai-discovery.service.d/ec2.conf":
        (f"{UNITS}/arthur-ai-discovery.service.d/ec2.conf", "644"),
}
if fetched != want_ec2:
    for src in sorted(set(fetched) | set(want_ec2)):
        if fetched.get(src) != want_ec2.get(src):
            print(f"FAIL: {TEMPLATE} installs {src} as {fetched.get(src)}, but it is run as "
                  f"{want_ec2.get(src)} (destination, mode)")
    sys.exit(1)
made = {d for args in re.findall(r"^\s*install -d\b(.*)$", script, re.M) for d in args.split()
        if d.startswith("/")} | {UNITS}
if any(os.path.dirname(dest) not in made for dest, _ in fetched.values()):
    print(f"FAIL: the install script fetches into a directory it does not create: "
          f"{sorted({os.path.dirname(d) for d, _ in fetched.values()} - made)}"); sys.exit(1)

# THE FILES COME FROM ONE URL, the document's baseUrl. Its default and the value the
# association passes are both this tree's URL at COMMIT, which the renderer pins; the
# association passes it so that a new pin updates the association, not only the document.
GH = "https://raw.githubusercontent.com/arthur-ai/arthur-engine/COMMIT/integrations/endpoint-ai-discovery"
if "BASE='{{ baseUrl }}'" not in script or \
        len(re.findall(rf"^\s+(?:default: |- ){re.escape(GH)}$", tpl, re.M)) != 2:
    print(f"FAIL: {TEMPLATE} must set BASE='{{{{ baseUrl }}}}' in the script, with the "
          f"document's default and the association's value both {GH}"); sys.exit(1)

# baseUrl IS SUBSTITUTED INTO THE SCRIPT, so its pattern admits no character the shell gives a
# meaning. And the stack's FileBaseUrl admits nothing the document refuses, or a mirror fails
# the association at deploy rather than at the parameter.
pat = re.search(r"^\s+allowedPattern: \"(.+)\"$", tpl, re.M)
mirror = re.search(r"^  FileBaseUrl:\n(?:    .*\n)*?    AllowedPattern: \"(.+)\"$", tpl, re.M)
if not pat or not mirror or mirror.group(1) != f"^({pat.group(1)[1:-1]})?$":
    print(f"FAIL: FileBaseUrl's AllowedPattern must be the document's baseUrl pattern, made "
          f"optional"); sys.exit(1)
for url in (GH.replace("COMMIT", "0" * 40), "https://mirror.example.com:8443/endpoint-ai-discovery"):
    if not re.fullmatch(pat.group(1), url):
        print(f"FAIL: the document's baseUrl pattern refuses {url}"); sys.exit(1)
for url in ("https://x.example/a'b", "https://x.example/a;b", "https://x.example/$(id)",
            "https://x.example/`id`", "https://x.example/a b", "https://x.example/a\nb",
            "https://x.example/", "http://x.example/a"):
    if re.fullmatch(pat.group(1), url):
        print(f"FAIL: the document's baseUrl pattern admits {url!r}"); sys.exit(1)

# THE MEMBER ROLE GRANTS EXACTLY WHAT THE SOURCE CALLS IN AN ACCOUNT. A call it lacks reads
# as a denied scope on every account; one the source never makes is access nobody needs.
# Organizations is the source credential's own, never the member role's.
granted = set(re.findall(r"^\s+- ((?:ec2|ssm):[A-Za-z]+)$", tpl, re.M))
role_name = (re.search(r"^  MemberRoleName:\n(?:    .*\n)*?    Default: (\S+)$", tpl, re.M) or [None, None])[1]
if os.path.exists(client):
    calls = re.findall(r"\b(ec2|ssm)\.(?:get_paginator\(\"([a-z_]+)\"\)|([a-z_]+)\()", reader)
    called = {f"{svc}:{''.join(w.title() for w in (paged or direct).split('_'))}"
              for svc, paged, direct in calls}
    if granted != called:
        print(f"FAIL: {TEMPLATE}'s member role grants {sorted(granted)}, but the ML Engine "
              f"calls {sorted(called)}"); sys.exit(1)
    connector = open(os.path.join(os.path.dirname(client), "connector.py")).read()
    default_role = (re.search(r'^DEFAULT_MEMBER_ROLE_NAME = "([^"]+)"$', connector, re.M) or [None, None])[1]
    if role_name != default_role:
        print(f"FAIL: {TEMPLATE} names the member role {role_name}, but the source's "
              f"member_role_name defaults to {default_role}"); sys.exit(1)
    role = "the member role grants what the ML Engine calls, under its default name"
else:
    role = "the ML Engine's reader is not in this checkout"
print(f"ec2 template: ok, no bashism {checked}; {len(fetched)} files from this tree, each "
      f"installed where it is run; one baseUrl, no shell metacharacter in it; {role}")

# THE RENDERED TEMPLATE PINS EACH FILE TO ITS OWN BYTES, as the rendered OS policy does.
committed = subprocess.run(["git", "-C", root, "cat-file", "-e", f"HEAD:./{TEMPLATE}"],
                           capture_output=True).returncode == 0
if not committed:
    print(f"render: skipped, {TEMPLATE} is not committed yet and the renderer reads HEAD")
else:
    r = subprocess.run([os.path.join(root, "tools", "render-cfn-template.sh"), "HEAD"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"FAIL: tools/render-cfn-template.sh HEAD exited {r.returncode}: {r.stderr.strip()}"); sys.exit(1)
    if re.search(r"/COMMIT/|SHA256_[A-Z]", r.stdout):
        print("FAIL: tools/render-cfn-template.sh left a placeholder in the template"); sys.exit(1)
    head = subprocess.run(["git", "-C", root, "rev-parse", "HEAD"], capture_output=True,
                          text=True).stdout.strip()
    at_head = GH.replace("/COMMIT/", f"/{head}/")
    if len(re.findall(rf"^\s+(?:default: |- ){re.escape(at_head)}$", r.stdout, re.M)) != 2:
        print(f"FAIL: the rendered template does not name {at_head} as the document's default "
              f"and the association's value"); sys.exit(1)
    pinned = re.findall(r"^\s*fetch (\S+) \S+ [0-7]+ ([0-9a-f]{64})$", r.stdout, re.M)
    if sorted(src for src, _ in pinned) != sorted(want_ec2):
        print(f"FAIL: the rendered template pins {sorted(src for src, _ in pinned)}, not the "
              f"files {TEMPLATE} fetches"); sys.exit(1)
    compared = 0
    for src, sha in pinned:
        if subprocess.run(["git", "-C", root, "diff", "--quiet", "HEAD", "--", src]).returncode != 0:
            continue
        compared += 1
        if hashlib.sha256(open(os.path.join(root, src), "rb").read()).hexdigest() != sha:
            print(f"FAIL: the rendered template pins {src} to {sha}, which is not its sha256"); sys.exit(1)
    print(f"render: ok, HEAD's template pins each file to its own sha256 "
          f"({compared} of {len(pinned)} compared; the rest differ from HEAD in this tree)"
          if compared < len(pinned) else
          f"render: ok, HEAD's template pins each of {len(pinned)} files to its own sha256")
VENDOR

[ "$fail" -eq 0 ] && echo "lint: PASS" || echo "lint: FAIL"
exit "$fail"
