#!/usr/bin/env python3
"""Generate an install Makefile from a package's own .meta.json.

A downloaded bits package carries .meta.json, which lists its whole runtime
closure (name, version, hash) and the
dependency graph of that closure — enough to fetch, unpack and relocate everything it needs
without a manifest, a Makefile in the store, or bits itself:

    meta2mk.py -a el9_amd64_gcc14 --package Python --version 3.12.13 --outdir /opt/sw
    cd /opt/sw && make -j8

Reuse packages from an accessible deployment with:

    make Python SYMLINK_PACKAGES_FROM=/path/to/deployment

Packages with matching architecture, family, version/revision and .build-hash
are symlinked without relocation. Other packages follow the normal download flow.

Downloading and unpacking are unordered, so they parallelise freely. Relocation
follows the dependency order, since post-relocate.sh runs check_dependencies.py
against each direct dependency's etc/deps/provides.json — those edges come from
the dependency_graph field in .meta.json, so the whole order is known before
anything is fetched.

    meta2mk.py <package-dir>|<tarball>|<url> [-o Makefile] [--outdir DIR] [--store URL]
    meta2mk.py --package <pkg> --version <v> -a <arch>     (look it up in the store)
    meta2mk.py --package <pkg> -a <arch> --list            (what the store has)
"""

import argparse
import glob
import hashlib
import io
import json
import os
import re
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request

RULES = r'''
# Fetch one tarball, trying its recorded architecture first, checked against the sha256
# the store records on the object (x-amz-meta-sha256). If AWS credentials are in the
# environment, S3 requests are signed so private stores work too; curl_fail turns a
# signed 403 into a fast "try the next architecture" instead of curl's default retries.
define download_tar
	@set -eu; mkdir -p '$(DOWNLOAD_DIR)'; \
	hash='$(3)'; tmp='$@.part'; trap 'rm -f "$$tmp" "$$tmp.hdr"' EXIT; \
	if [ -n "$${AWS_ACCESS_KEY_ID:-}" ] && [ -n "$${AWS_SECRET_ACCESS_KEY:-}" ]; then \
	  region="$${AWS_REGION:-$${AWS_DEFAULT_REGION:-us-east-1}}"; \
	  S3_ARGS=(--aws-sigv4 "aws:amz:$$region:s3" \
	    --user "$${AWS_ACCESS_KEY_ID}:$${AWS_SECRET_ACCESS_KEY}" \
	    -H "x-amz-content-sha256: e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"); \
	  [ -z "$${AWS_SESSION_TOKEN:-}" ] || S3_ARGS+=(-H "x-amz-security-token: $${AWS_SESSION_TOKEN}"); \
	  curl_get() { curl -fsSL "$${S3_ARGS[@]}" "$$@"; }; \
	else \
	  curl_get() { curl -fsSL "$$@"; }; \
	fi; \
	curl_fail() { \
	  local rc; curl_get "$$@"; rc=$$?; \
	  if [ $$rc -eq 22 ] && [ -s "$$tmp.hdr" ] \
	     && grep -qi '^HTTP/[^ ]* 403' "$$tmp.hdr" \
	     && [ -n "$${AWS_ACCESS_KEY_ID:-}" ]; then return 9; fi; \
	  return $$rc; \
	}; \
	echo "downloading $(1) $(2)"; \
	for a in $($(1)_ARCHES); do \
	  url="$(BASE_URL)/$$a/store/$${hash%$${hash#??}}/$$hash/$(1)-$(2).$$a.tar.gz"; \
	  case "$$url" in \
	    http*) curl_fail -D "$$tmp.hdr" -o "$$tmp" "$$url" || continue; \
	           want=$$(sed -n 's/.*[Xx]-[Aa]mz-[Mm]eta-sha256: *\(sha256:\)\{0,1\}\([0-9a-f]\{64\}\).*/\2/p' "$$tmp.hdr" | tr -d '\r'); \
	           if [ -n "$$want" ]; then got=$$(sha256sum "$$tmp" | cut -d' ' -f1); \
	             [ "$$want" = "$$got" ] || { echo "ERROR: $(1): sha256 mismatch" >&2; exit 1; }; \
	           else echo "WARNING: $(1): store records no sha256" >&2; fi ;; \
	    *) src="$${url#file://}"; [ -f "$$src" ] || continue; cp "$$src" "$$tmp" ;; \
	  esac; \
	  mv "$$tmp" '$@'; exit 0; \
	done; \
	echo "ERROR: $(1) $(2) not found under $(ARCHES)" >&2; exit 1
endef

# A package is trusted only when its .build-hash holds its hash — that marker
# is written after relocation, so anything else (interrupted tar, interrupted
# relocation, a leftover from a killed run) is incomplete by definition and is
# deleted and unpacked again. That makes the unpack atomic without staging
# directories: either the marker is there, or the tree is rebuilt from scratch.
define unpack_package
	@set -eu; mkdir -p '$(INSTALL_DIR)' '$(STAMP_DIR)'; \
	if [ -n "$($(1)_LINK_SOURCE)" ] && [ -z "$($(1)_INSTALLED)" ]; then \
	  src="$($(1)_LINK_SOURCE)"; src="$${src%/}"; dest="$($(1)_LINK_DEST)"; \
	  [ "$$(cat "$$src/.build-hash" 2>/dev/null)" = "$(3)" ] \
	    || { echo "ERROR: symlink source hash changed or disappeared: $$src" >&2; exit 1; }; \
	  mkdir -p "$${dest%/*}"; \
	  if [ -L "$$dest" ]; then \
	    [ "$$(readlink -f "$$dest")" = "$$(readlink -f "$$src")" ] \
	      || { echo "ERROR: conflicting symlink: $$dest" >&2; exit 1; }; \
	  elif [ -e "$$dest" ]; then \
	    echo "ERROR: refusing to replace existing package: $$dest" >&2; exit 1; \
	  else ln -s "$$src" "$$dest"; fi; \
	elif [ -z "$($(1)_INSTALLED)" ]; then \
	  for a in $($(1)_ARCHES); do \
	    for d in "$(INSTALL_DIR)/$$a"/*/"$(1)/$(2)" "$(INSTALL_DIR)/$$a/$(1)/$(2)"; do \
	      [ -d "$$d" ] || continue; \
	      echo "discarding unfinished $(1) $(2)"; rm -rf "$$d"; \
	    done; \
	  done; \
	  echo "unpacking $(1) $(2)"; \
	  tar -xzf '$(call archive,$(1),$(2),$(3))' -C '$(INSTALL_DIR)'; \
	fi; \
	touch '$@'
endef

# relocate-me.sh expects to run from the install root with WORK_DIR set, and
# `bash -e` so a failing check_dependencies.py fails the build. Success writes
# <pkgdir>/.build-hash: the marker `bits build` writes and reads, so a package
# installed here is not rebuilt, and a half-relocated one is not skipped.
define relocate_package
	@set -eu; found=0; \
	if [ -n "$($(1)_INSTALLED)$($(1)_LINK_SOURCE)" ]; then touch '$@'; exit 0; fi; \
	for a in $($(1)_ARCHES); do \
	  for s in "$(INSTALL_DIR)/$$a"/*/"$(1)/$(2)/relocate-me.sh" \
	           "$(INSTALL_DIR)/$$a/$(1)/$(2)/relocate-me.sh"; do \
	    [ -f "$$s" ] || continue; found=1; d="$$(dirname "$$s")"; \
	    if [ "$$(cat "$$d/.build-hash" 2>/dev/null)" = "$(3)" ]; then continue; fi; \
	    echo "relocating $(1) $(2)"; \
	    (cd '$(INSTALL_DIR)' && WORK_DIR='$(INSTALL_DIR)' bash -e "$$s" \
	      > "$(STAMP_DIR)/$(1).relocate.log" 2>&1) \
	      || { echo "FAILED $(1) - see $(STAMP_DIR)/$(1).relocate.log" >&2; exit 1; }; \
	    printf '%s\n' '$(3)' > "$$d/.build-hash"; \
	  done; \
	done; \
	[ "$$found" = 1 ] || { echo "ERROR: no relocate-me.sh for $(1) $(2)" >&2; exit 1; }; \
	touch '$@'
endef

# Publish one package's modulefiles into MODULE_DIR, from either package
# directory layout. Scoped to the package's own directory (no install-tree
# globbing); each package target calls it for itself, so no package re-globs
# the whole tree. install_modulefiles_stamp re-publishes the full set once at
# install time and records it to skip no-change runs.
define publish_modulefiles
	@set -eu; \
	found=0; \
	for a in $($(1)_ARCHES); do \
	  for d in "$(INSTALL_DIR)/$$a"/*/"$(1)/$(2)" "$(INSTALL_DIR)/$$a/$(1)/$(2)"; do \
	    src="$$d/etc/modulefiles"; [ -d "$$src" ] || continue; found=1; \
	    for f in "$$src"/*; do \
	      [ -f "$$f" ] || continue; \
	      module="$${f##*/}"; \
	      dest="$(MODULE_DIR)/$$a/$$module/$(2)"; \
	      cmp -s "$$f" "$$dest" && continue; \
	      mkdir -p "$${dest%/*}"; \
	      tmp=$$(mktemp "$$dest.tmp.XXXXXX"); cp -p "$$f" "$$tmp"; mv -f "$$tmp" "$$dest"; \
	    done; \
	  done; \
	done; \
	[ "$$found" = 1 ] || true
endef

# Publish every modulefile in the tree into MODULE_DIR, once per install, and
# record the set so a no-change run skips the copies. Each package target
# publishes its own files as it finishes (publish_modulefiles); install runs
# this rule so the full set is published a final time before tidy_up.
define install_modulefiles_stamp
	@set -eu; mkdir -p '$(MODULE_DIR)'; \
	list='$(MODULE_DIR)/.list'; \
	{ for a in $(ARCHES); do find "$(INSTALL_DIR)/$$a" -type f -path '*/etc/modulefiles/*' 2>/dev/null; done; } | sort > "$$list.tmp"; \
	if [ -f "$$list" ] && cmp -s "$$list" "$$list.tmp"; then \
	  rm -f "$$list.tmp"; exit 0; \
	fi; \
	mv -f "$$list.tmp" "$$list"; \
	for a in $(ARCHES); do \
	  for d in "$(INSTALL_DIR)/$$a"/*/*/*/etc/modulefiles \
	           "$(INSTALL_DIR)/$$a"/*/*/etc/modulefiles; do \
	    [ -d "$$d" ] || continue; \
	    for f in "$$d"/*; do \
	      [ -f "$$f" ] || continue; \
	      pkgdir="$${f%/etc/modulefiles/*}"; version="$${pkgdir##*/}"; \
	      module="$${f##*/}"; dest="$(MODULE_DIR)/$$a/$$module/$$version"; \
	      cmp -s "$$f" "$$dest" && continue; \
	      mkdir -p "$${dest%/*}"; \
	      tmp=$$(mktemp "$$dest.tmp.XXXXXX"); cp -p "$$f" "$$tmp"; mv -f "$$tmp" "$$dest"; \
	    done; \
	  done; \
	done
endef

# package, version-revision, hash
define package_rules
$(call archive,$(1),$(2),$(3)):
	$$(call download_tar,$(1),$(2),$(3))

$(call unpacked,$(1),$(2),$(3)): $(if $(strip $($(1)_INSTALLED)$($(1)_LINK_SOURCE)),,$(call archive,$(1),$(2),$(3)))
	$$(call unpack_package,$(1),$(2),$(3))

$(call relocated,$(1),$(2),$(3)): $(call unpacked,$(1),$(2),$(3))
	$$(call relocate_package,$(1),$(2),$(3))

.PHONY: $(1)
$(1): $(call relocated,$(1),$(2),$(3))
	$$(call publish_modulefiles,$(1),$(2))
endef
'''

DEFAULT_STORE = "https://s3.cern.ch/new-bitsrep/TARS"


def var_name(package):
  return "".join(c if c.isalnum() else "_" for c in package).upper()


# -- the store ------------------------------------------------------------------

DEFAULT_ENDPOINT = "https://s3.cern.ch"


def resolve_store(store, fail):
  """Normalise --store to a URL ending in /TARS.

  Accepts what you would plausibly type: a full URL, a local directory, or a
  bucket name on the CERN endpoint — including bits' own b3://bucket[::rw].
  """
  if store.startswith(("http://", "https://", "file://")):
    return store
  bucket = re.sub(r"^(b3|s3)://", "", store).split("::")[0].strip("/")
  local = os.path.abspath(os.path.expanduser(store))
  if os.path.isdir(local):                       # a local TARS directory
    return "file://" + local
  if bucket and "/" not in bucket:               # a bucket on the CERN endpoint
    return "%s/%s/TARS" % (DEFAULT_ENDPOINT, bucket)
  fail("--store %s is not a URL, a directory, or a bucket name" % store)


def bucket_root(store):
  """The store root that holds MANIFESTS/, i.e. the TARS parent."""
  root = store.rstrip("/")
  return root[:-len("/TARS")] if root.endswith("/TARS") else root


def _is_s3_url(url):
  host = (urllib.parse.urlparse(url).hostname or "").lower()
  if not host:
    return False
  if host == "s3.cern.ch" or host.endswith(".s3.cern.ch"):
    return True
  if host.endswith(".amazonaws.com"):
    return True
  for var in ("BITS_S3_ENDPOINT_URL", "S3_ENDPOINT_URL"):
    endpoint = os.environ.get(var)
    if endpoint and urllib.parse.urlparse(endpoint).hostname == host:
      return True
  return False


# A SigV4 signature is valid for fifteen minutes; re-signing every request costs a
# botocore round-trip through the credential chain, so sign once per object and
# reuse it within that window.
_S3_SIGN_CACHE = {}


def _signed_request(url):
  """A urllib Request carrying an AWS SigV4 signature, or None without credentials."""
  if not _is_s3_url(url):
    return None
  now = time.time()
  cached = _S3_SIGN_CACHE.get(url)
  if cached and now - cached[0] < 900:
    return cached[1]
  try:
    import warnings
    with warnings.catch_warnings():
      warnings.simplefilter("ignore")
      import botocore.session
      from botocore.auth import S3SigV4Auth
      from botocore.awsrequest import AWSRequest
  except ImportError:
    return None
  try:
    session = botocore.session.get_session()
    creds = session.get_credentials()
    if creds is None:
      return None
    region = (os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
              or session.get_config_variable("region") or "us-east-1")
    req = AWSRequest(method="GET", url=url)
    S3SigV4Auth(creds, "s3", region).add_auth(req)
    prepared = req.prepare()
  except Exception:
    return None
  request = urllib.request.Request(url, headers=dict(prepared.headers))
  _S3_SIGN_CACHE[url] = (now, request)
  return request


def _open(url, timeout=30, sign_first=False):
  """urlopen, retrying S3 URLs with SigV4 credentials when anonymous access is denied.

  With sign_first the signed request is tried first (private stores answer a
  403 to the anonymous attempt, which is one extra network round-trip per
  object); otherwise the anonymous request goes first and signing is the
  fallback, so public stores and mocking keep their plain behaviour.
  """
  if sign_first:
    signed = _signed_request(url)
    if signed is not None:
      return urllib.request.urlopen(signed, timeout=timeout)
  try:
    return urllib.request.urlopen(url, timeout=timeout)
  except urllib.error.HTTPError as exc:
    if exc.code not in (401, 403):
      raise
    signed = _signed_request(url)
    if signed is None:
      raise
    exc.close()
    return urllib.request.urlopen(signed, timeout=timeout)


def _fetch_range(url, timeout=30):
  """The first 8 MiB of *url*, without pulling the rest of the object."""
  with _open(url, timeout=timeout, sign_first=True) as resp:
    return resp.read(8 << 20)


def _read_hash(url):
  """The body of a rev-index hash object: the package hash, as a string.

  Reads just the first bytes (the hash is short), and treats a missing
  object (HTTP 404, or a file:// path that does not exist) as None.
  """
  try:
    return _fetch_range(url, timeout=30).decode().strip()
  except (urllib.error.HTTPError, urllib.error.URLError):
    return None


def _fetch(url, timeout=30):
  if url.startswith("file://"):
    with open(url[len("file://"):], "rb") as fh:
      return fh.read()
  with _open(url, timeout=timeout) as resp:
    return resp.read()


_REV_RE = re.compile(r"(?:local)?[0-9]+$|[0-9a-f]{40}$")


def _list_keys(root, prefix):
  """Leaf names under *prefix* in the store (S3 listing, or a glob for file://)."""
  if root.startswith("file://"):
    return sorted(os.path.basename(f)
                  for f in glob.glob(os.path.join(root[len("file://"):], prefix + "*")))
  keys, token = [], None
  while True:
    url = "%s?list-type=2&prefix=%s" % (root, urllib.parse.quote(prefix, safe=""))
    if token:
      url += "&continuation-token=" + urllib.parse.quote(token, safe="")
    body = _fetch(url).decode()
    keys += [k.split("/")[-1] for k in re.findall(r"<Key>([^<]+)</Key>", body)]
    if "<IsTruncated>true</IsTruncated>" not in body:
      return sorted(keys)
    token = re.search(r"<NextContinuationToken>([^<]+)<", body).group(1)


def list_builds(store, arch, package):
  """[(version, revision)] published for *package*, from the rev-index markers."""
  prefix = "MANIFESTS/rev-index/%s/%s/" % (arch, package)
  out = []
  for leaf in _list_keys(bucket_root(store), prefix):
    version, _, revision = leaf.rpartition("-")
    if version and _REV_RE.match(revision):
      out.append((version, revision))
  return sorted(set(out))


def list_packages(store, arch):
  """Package names that have rev-index markers for *arch*."""
  root = bucket_root(store)
  prefix = "MANIFESTS/rev-index/%s/" % arch
  if root.startswith("file://"):
    return sorted(os.path.basename(d.rstrip("/"))
                  for d in glob.glob(os.path.join(root[len("file://"):], prefix + "*/")))
  names, token = set(), None
  while True:
    url = ("%s?list-type=2&delimiter=%%2F&prefix=%s"
           % (root, urllib.parse.quote(prefix, safe="")))
    if token:
      url += "&continuation-token=" + urllib.parse.quote(token, safe="")
    body = _fetch(url).decode()
    names.update(p.rstrip("/").split("/")[-1]
                 for p in re.findall(r"<Prefix>([^<]+)</Prefix>", body)
                 if p != prefix)
    if "<IsTruncated>true</IsTruncated>" not in body:
      return sorted(names)
    token = re.search(r"<NextContinuationToken>([^<]+)<", body).group(1)


def show_builds(store, arch, package, reason=""):
  """Print what the store has for *package*; never returns (exits)."""
  builds = list_builds(store, arch, package)
  if not builds:
    known = list_packages(store, arch)
    msg = reason or ("no published build of %s for %s." % (package, arch))
    if known:
      near = [k for k in known if package.lower() in k.lower()]
      msg += "\nPackages in the store's rev-index: %s" % " ".join(near or known[:40])
      if not near and len(known) > 40:
        msg += " … (%d more)" % (len(known) - 40)
    raise SystemExit(msg)
  print("%sAvailable builds of %s for %s:" % (reason, package, arch), file=sys.stderr)
  for version, revision in builds:
    print("  --version %-20s --revision %s" % (version, revision), file=sys.stderr)
  raise SystemExit(0 if not reason else 1)


def resolve_build(store, arch, package, version, revision=None):
  """Return (revision, hash) for (arch, package, version[, revision]).

  A revision that is itself a 40-hex hash (the usual case: bits sets revision =
  hash) is used as-is, with no store round-trip. Without one, the rev-index
  markers bits writes for every published build —
  MANIFESTS/rev-index/<arch>/<pkg>/<version>-<revision> — are listed and the
  single match is used (its body is the hash, which the caller re-reads from
  the marker only when it is not the revision).
  """
  if revision and re.fullmatch(r"[0-9a-f]{40}", revision):
    return revision, revision
  # bits stores a tarball under its package hash, and for ordinary builds the
  # revision IS that hash — so without a revision the hash is the package name
  # and no store listing is needed. The rev-index (one S3 listing) is consulted
  # only to prove the version is unambiguous, and only when --revision is not
  # given. A short (non-40-hex) revision still needs its hash read from the
  # marker object, one small ranged GET.
  root = bucket_root(store)
  prefix = "MANIFESTS/rev-index/%s/%s/%s-" % (arch, package, version)
  if revision:
    pkg_hash = _read_hash("%s/%s%s" % (root, prefix, revision))
    if pkg_hash is None:
      show_builds(store, arch, package,
                  "error: no build %s-%s of %s for %s. " % (version, revision, package, arch))
    return revision, pkg_hash
  revisions = [r for v, r in list_builds(store, arch, package) if v == version]
  if not revisions:
    show_builds(store, arch, package,
                "error: no build of %s %s for %s. " % (package, version, arch))
  if len(revisions) > 1:
    show_builds(store, arch, package,
                "error: %d revisions of %s %s, pass --revision. "
                % (len(revisions), package, version))
  return revisions[0], revisions[0]


def hash_object(store, arch, pkg_hash):
  """(url, filename) of the tarball stored under *pkg_hash*, or (None, None).

  The store is content-addressed, so the hash alone locates the object; the
  listing supplies its name, which is why neither a version nor a revision is
  needed. Tried in the target architecture, then in share.

  Ordinary builds name the tarball <root package>-<version>.<arch>.tar.gz, and
  the Makefile strips the trailing .<arch> part anyway, so when a name is not
  known (the --hash path) the listing is avoided on the fast route: each
  candidate URL is probed with a ranged GET first (one request, and the store
  answers 404 without credentials), and the listing runs only if none hits.
  """
  if (not store.startswith("file://")
          and os.environ.get("BITS_MK_PROBE", "1") != "0"):
    # A ranged GET on each candidate URL hits (200) when the object exists and
    # 404s otherwise; it needs no name and no listing. Any other error falls
    # through to the listing below, which is the safe default.
    for a in (arch, "share"):
      name = "unknown-%s.%s.tar.gz" % (pkg_hash[:12], a)
      url = "%s/%s/store/%s/%s/%s" % (store.rstrip("/"), a, pkg_hash[:2],
                                      pkg_hash, name)
      try:
        _fetch_range(url, timeout=30)
        return url, name
      except (urllib.error.HTTPError, urllib.error.URLError):
        continue
  for a in (arch, "share"):
    prefix = "TARS/%s/store/%s/%s/" % (a, pkg_hash[:2], pkg_hash)
    for name in _list_keys(bucket_root(store), prefix):
      if name.endswith(".tar.gz"):
        return "%s/%s/store/%s/%s/%s" % (store.rstrip("/"), a, pkg_hash[:2],
                                         pkg_hash, name), name
  return None, None


def tarball_url(store, arch, package, version, revision, pkg_hash):
  ver_rev = "%s-%s" % (version, revision) if revision else version
  return "%s/%s/store/%s/%s/%s-%s.%s.tar.gz" % (store.rstrip("/"), arch,
                                                pkg_hash[:2], pkg_hash,
                                                package, ver_rev, arch)


# -- what is already here -------------------------------------------------------

def installed_path(install_dir, arch, package, ver_rev):
  """The directory of an already-unpacked (arch|share) package, or None."""
  for a in (arch, "share"):
    for pattern in (os.path.join(install_dir, a, "*", package, ver_rev, ".meta.json"),
                    os.path.join(install_dir, a, package, ver_rev, ".meta.json")):
      found = sorted(glob.glob(pattern))
      if found:
        return os.path.dirname(found[0])
  return None


def fetch_tarball(url, install_dir, name):
  """Download *url* into <install_dir>/downloads under the name the generated
  Makefile expects, and return the local path. An existing copy is reused, so
  the package is fetched once and `make` then skips its download.

  Verified against the sha256 the store records on the object.
  """
  download_dir = os.path.join(install_dir, "downloads")
  dest = os.path.join(download_dir, name)
  if os.path.isfile(dest):
    print("using %s" % dest, file=sys.stderr)
    return dest
  os.makedirs(download_dir, exist_ok=True)
  print("downloading %s" % os.path.basename(dest), file=sys.stderr)
  tmp = dest + ".part"
  with _open(url, timeout=300) as resp:
    want = (resp.headers.get("x-amz-meta-sha256") or "").replace("sha256:", "").strip()
    digest = hashlib.sha256()
    with open(tmp, "wb") as fh:
      for chunk in iter(lambda: resp.read(1 << 20), b""):
        digest.update(chunk)
        fh.write(chunk)
  if want and digest.hexdigest() != want:
    os.unlink(tmp)
    raise SystemExit("error: %s: sha256 mismatch (store says %s, got %s)"
                     % (os.path.basename(dest), want, digest.hexdigest()))
  if not want:
    print("warning: the store records no sha256 for %s" % os.path.basename(dest),
          file=sys.stderr)
  os.replace(tmp, dest)
  return dest


# -- reading the package --------------------------------------------------------

def read_package(source):
  """Return the .meta.json of a package directory or tarball (local path or
  http(s) URL).

  A URL is streamed and abandoned as soon as .meta.json has been read, so the
  Makefile can be generated without pulling down the whole tarball.
  """
  if source.startswith(("http://", "https://")):
    # Only the head of the tarball is fetched: .meta.json is stored near the
    # front, so the whole object is never pulled just to read the graph.
    return _read_from_tar(_fetch_range(source, timeout=120), source)
  if os.path.isdir(source):
    with open(os.path.join(source, ".meta.json")) as fh:
      return json.load(fh)
  with tarfile.open(source, "r:*") as tf:
    return _read_from_tar(tf, source)


def _read_from_tar(tf, source):
  """.meta.json from a tarfile; *tf* may also be the bytes of its head."""
  if isinstance(tf, (bytes, bytearray)):
    tf = tarfile.open(fileobj=io.BytesIO(tf), mode="r:*")
  with tf:
    for member in tf:
      if member.name.count("/") <= 6 and member.name.endswith("/.meta.json"):
        return json.loads(tf.extractfile(member).read().decode("utf-8"))
  raise SystemExit("error: no .meta.json in %s" % source)


def graph_of(meta):
  """{pkg: [deps]} — the runtime edges bits records in .meta.json."""
  graph = meta.get("dependency_graph")
  return {pkg: list(deps) for pkg, deps in graph.items()} \
      if isinstance(graph, dict) else {}


def closure(meta):
  """[(name, version-revision, hash)] this package needs at runtime, itself last.

  Omit defaults-release and system-externals from dependencies. Either can
  still be requested directly. The build closure is left out because
  dependency_graph describes runtime edges.
  """
  deps = meta["dependencies"]
  wanted = [e for e in deps["recursive"]["runtime"]
            if e["name"] not in ("defaults-release", "system-externals")]
  pkg = meta["package"]
  out, seen = [], set()
  for entry in wanted + [pkg]:
    key = (entry["name"], entry["hash"])
    if key not in seen:
      seen.add(key)
      revision = str(entry.get("revision") or "")
      ver_rev = "%s-%s" % (entry["version"], revision) if revision else entry["version"]
      out.append((entry["name"], ver_rev, entry["hash"]))
  return out


# -- the Makefile ---------------------------------------------------------------

def generate(meta, store, install_dir=None):
  arch = meta["architecture"]
  root = meta["package"]["name"]
  pkgs = closure(meta)
  edges = graph_of(meta)
  if not edges and root != "system-externals" and len(pkgs) > 1:
    raise SystemExit(
      "error: %s carries no dependency_graph in its .meta.json — it was built "
      "before bits recorded the graph, so the relocation order is unknown. "
      "Rebuild it." % root)
  entries = {entry["name"]: entry for entry in
             meta["dependencies"]["recursive"]["runtime"] + [meta["package"]]}
  arches = list(dict.fromkeys([arch, "share"] + [
    entries[p]["effective_architecture"] for p, _, _ in pkgs
    if entries[p].get("effective_architecture")]))

  out = ["# Install Makefile for %s %s, generated by meta2mk.py from its .meta.json."
         % (root, meta["package"]["version"]),
         "# Download and unpack are unordered; relocation follows the dependency order below.",
         "",
         "ARCH := %s" % arch,
         "ARCHES := %s" % " ".join(arches),
         "BASE_URL := %s" % store.rstrip("/"),
         "INSTALL_DIR := %s" % (os.path.abspath(install_dir) if install_dir else "$(CURDIR)"),
         "DOWNLOAD_DIR := $(INSTALL_DIR)/downloads",
         "STAMP_DIR := $(INSTALL_DIR)/.bits-installed/$(ARCH)",
         "MODULE_DIR := $(INSTALL_DIR)/Modules/modulefiles",
         "SYMLINK_PACKAGES_FROM ?=",
         "_SYMLINK_ROOT := $(if $(SYMLINK_PACKAGES_FROM),$(abspath $(SYMLINK_PACKAGES_FROM)))",
         "",
         "PACKAGES := %s" % " ".join(p for p, _, _ in pkgs),
         ""]
  out += ["# Per package, written once and referenced everywhere else:",
          "#   <pkg>_V  version",
          "#   <pkg>_R  revision — the package hash, or empty (force_revision: \"\")",
          "#   <pkg>_H  store hash, only when it is not the revision",
          "#   <pkg>_D  the packages it must wait for (bits' runtime edges)",
          "verrev = $(if $($(1)_R),$($(1)_V)-$($(1)_R),$($(1)_V))",
          "hash   = $(or $($(1)_H),$($(1)_R))"]
  names = {p for p, _, _ in pkgs}
  for package, _, pkg_hash in pkgs:
    entry = entries[package]
    revision = str(entry.get("revision") or "")
    deps = [d for d in edges.get(package, ()) if d in names and d != package]
    out += ["",
            "%s_V := %s" % (package, entry["version"]),
            "%s_R := %s" % (package, revision)]
    if revision != pkg_hash:
      out.append("%s_H := %s" % (package, pkg_hash))
    out.append("%s_D := %s" % (package, " ".join(deps)))
  out += ["",
          "# <version>-<revision>, or bare <version> when the package has no revision",
          '# (force_revision: "") — that is also how bits names the tarball.',
          "archive = $(DOWNLOAD_DIR)/$(1)-$(2).tar.gz",
          "",
          "# The .build-hash of package $(1) $(2) when it is installed AND that",
          "# marker holds its hash $(3); empty otherwise. $(wildcard)/$(file) are",
          "# evaluated while make PARSES this file, so an installed package gets no",
          "# archive prerequisite below and its tarball is never downloaded.",
          "installed = $(strip $(foreach m,$(wildcard $(foreach a,$(ARCHES),"
          "$(INSTALL_DIR)/$(a)/*/$(1)/$(2)/.build-hash "
          "$(INSTALL_DIR)/$(a)/$(1)/$(2)/.build-hash)),"
          "$(if $(filter $(3),$(file <$(m))),$(m))))",
          "unpacked = $(STAMP_DIR)/unpacked-$(1)-$(3)",
          "relocated = $(STAMP_DIR)/relocated-$(1)-$(3)",
          "",
          ".DEFAULT_GOAL := install",
          ".PHONY: install reinstall download unpack modulefiles clean help",
          "",
          "# Is the requested package itself already installed? Its .build-hash",
          "# (the marker `bits build` writes and reads) must hold its hash. Checked",
          "# while make parses this file, so `make` on a finished tree does nothing",
          "# at all rather than walking every package. `make reinstall` ignores it.",
          "ROOT := %s" % root,
          "ROOT_VERREV := $(call verrev,$(ROOT))",
          "ROOT_HASH := $(call hash,$(ROOT))",
          "root_installed := $(if $(_SYMLINK_ROOT),,$(call installed,$(ROOT),$(ROOT_VERREV),$(ROOT_HASH)))",
          "",
          "ifeq ($(strip $(FORCE))$(strip $(root_installed)),)",
          "install:",
          "\t$(call install_modulefiles_stamp)",
          "\t$(call tidy_up)",
          "else ifneq ($(strip $(FORCE)),)",
          "install:",
          "\t$(call install_modulefiles_stamp)",
          "\t$(call tidy_up)",
          "else",
          "install:",
          "\t$(call install_modulefiles_stamp)",
          '\t@echo "$(ROOT) $(ROOT_VERREV) is already installed in $(INSTALL_DIR)"',
          "\t@echo \"  ($(root_installed) matches) — 'make reinstall' re-checks every package\"",
          "endif",
          "",
          "# Drop the stamps and run again with the root check bypassed, so every",
          "# package is re-examined against its own .build-hash.",
          "reinstall:",
          "\t@rm -rf '$(STAMP_DIR)'",
          "\t@$(MAKE) --no-print-directory FORCE=1 install",
          "modulefiles:",
          "\t$(call install_modulefiles_stamp)",
          "",
           "# The modulefiles of the packages actually present under INSTALL_DIR,",
           "# whatever their version - a different (superset) view than",
           "# modulefiles, which publishes exactly this install's set.",
           "packagefiles:",
           "\t@set -eu; mkdir -p '$(MODULE_DIR)'; \\",
           "\tfor a in $(ARCHES); do \\",
           "\t  for d in \"$(INSTALL_DIR)/$$a\"/*/*/*/etc/modulefiles \\",
           "\t           \"$(INSTALL_DIR)/$$a\"/*/*/etc/modulefiles; do \\",
           "\t    [ -d \"$$d\" ] || continue; \\",
           "\t    for f in \"$$d\"/*; do \\",
           "\t      [ -f \"$$f\" ] || continue; \\",
           "\t      pkgdir=\"$${f%/etc/modulefiles/*}\"; version=\"$${pkgdir##*/}\"; \\",
           "\t      module=\"$${f##*/}\"; dest=\"$(MODULE_DIR)/$$a/$$module/$$version\"; \\",
           "\t      cmp -s \"$$f\" \"$$dest\" && continue; \\",
           "\t      mkdir -p \"$${dest%/*}\"; \\",
           "\t      tmp=$$(mktemp \"$$dest.tmp.XXXXXX\"); cp -p \"$$f\" \"$$tmp\"; mv -f \"$$tmp\" \"$$dest\"; \\",
           "\t    done; \\",
           "\t  done; \\",
           "\tdone",
           "",
          "# The tarballs and stamps are a cache, not state: each package records",
          "# its own .build-hash, so a later run re-derives everything from the",
          "# tree. A finished install therefore cleans up after itself; KEEP=1",
          "# leaves both in place (for another install into the same tree, say).",
          "define tidy_up",
          "\t@$(if $(strip $(KEEP)),echo 'keeping $(DOWNLOAD_DIR) and $(STAMP_DIR)',"
          "rm -rf '$(DOWNLOAD_DIR)' '$(INSTALL_DIR)/.bits-installed' && "
          "echo 'installed $(ROOT) $(ROOT_VERREV); removed the downloads and stamps')",
          "endef",
          "",
          "clean:",
          "\t@rm -rf '$(DOWNLOAD_DIR)' '$(INSTALL_DIR)/.bits-installed'",
          "\t@echo 'removed $(DOWNLOAD_DIR) and $(INSTALL_DIR)/.bits-installed'",
          "",
          RULES]
  out += ["# A completed default install only checks the root marker.",
          "NEED_RULES := $(if $(strip $(FORCE)$(filter-out install,$(or $(MAKECMDGOALS),install))),1,$(if $(root_installed),,1))",
          "ifneq ($(NEED_RULES),)",
          "symlink_source = $(firstword $(foreach d,$(wildcard $($(1)_LINK_CANDIDATES)),"
          "$(if $(wildcard $(d).build-hash),$(if $(filter $(2),$(file <$(d).build-hash)),$(d)))))"]
  for package, ver_rev, pkg_hash in pkgs:
    entry = entries[package]
    package_arch = entry.get("effective_architecture") or arch
    family = entry.get("pkg_family") or ""
    parent = "/".join(filter(None, (package_arch, family, package)))
    fallback = "%s/%s%s" % (package_arch, "" if family else "*/", package)
    candidates = " ".join("$(_SYMLINK_ROOT)/%s/%s/" % (path, ver_rev)
                          for path in (parent, fallback))
    out += ["%s_ARCHES := %s $(filter-out %s,$(ARCHES))" % (package, package_arch, package_arch),
            "%s_INSTALLED := $(call installed,%s,%s,%s)" % (package, package, ver_rev, pkg_hash),
            "%s_LINK_CANDIDATES := $(if $(_SYMLINK_ROOT),%s)" % (package, candidates),
            "%s_LINK_SOURCE := $(call symlink_source,%s,%s)" % (package, package, pkg_hash),
            "%s_LINK_DEST := $(INSTALL_DIR)/%s/%s" % (package, parent, ver_rev)]
  out += ["ARCHIVES := $(foreach p,$(PACKAGES),$(call archive,$(p),$(call verrev,$(p))))",
          "UNPACKED := $(foreach p,$(PACKAGES),$(call unpacked,$(p),$(call verrev,$(p)),$(call hash,$(p))))",
          "RELOCATED := $(foreach p,$(PACKAGES),$(call relocated,$(p),$(call verrev,$(p)),$(call hash,$(p))))",
          "ifeq ($(strip $(FORCE))$(strip $(root_installed)),)",
          "install: $(RELOCATED)",
          "else ifneq ($(strip $(FORCE)),)",
          "install: $(RELOCATED)",
          "endif",
          "unpack: $(UNPACKED)",
          "download: $(ARCHIVES)",
          "$(foreach p,$(PACKAGES),"
          "$(eval $(call package_rules,$(p),$(call verrev,$(p)),$(call hash,$(p)))))",
          "",
          "# Relocation order: each package waits for the ones it depends on.",
          "$(foreach p,$(PACKAGES),$(eval "
          "$(call relocated,$(p),$(call verrev,$(p)),$(call hash,$(p))): "
          "$(foreach d,$($(p)_D),"
          "$(call relocated,$(d),$(call verrev,$(d)),$(call hash,$(d))))))",
          "endif", ""]

  out += ["",
          "help:",
          '\t@echo "make            download, unpack and relocate %s and its %d dependencies"'
          % (root, len(pkgs) - 1),
          '\t@echo "make unpack     stop after unpacking (no relocation)"',
          '\t@echo "make download   only fetch the tarballs"',
          '\t@echo "make modulefiles  publish modulefiles from installed packages"',
          '\t@echo "make <package> SYMLINK_PACKAGES_FROM=/deployment  link matching packages"',
          '\t@echo "make reinstall  re-check every package even if $(ROOT) is installed"',
          '\t@echo "make clean      drop the downloads and stamps (packages stay)"',
          '\t@echo "make KEEP=1     install without cleaning up afterwards"',
          '\t@echo "make -j8 ...    in parallel; INSTALL_DIR=$(INSTALL_DIR)"',
          ""]
  return "\n".join(out)


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                   formatter_class=argparse.RawDescriptionHelpFormatter)
  parser.add_argument("source", nargs="?",
                      help="package directory, or tarball as a path or http(s) URL. "
                      "Omit it and use --package/--version to look the tarball up in "
                      "the store.")
  byname = parser.add_argument_group("look the package up in the store instead")
  byname.add_argument("--package", help="package name, e.g. gcc")
  byname.add_argument("--version", help="package version, e.g. 14.3.1")
  byname.add_argument("--revision", help="revision (usually the 40-char hash); "
                                         "resolved via the store's rev-index when it is not")
  byname.add_argument("--hash", help="install the object stored under this hash; needs no "
                                     "version or rev-index entry, so it also reaches packages "
                                     "built with force_revision: \"\"")
  byname.add_argument("--list", action="store_true",
                      help="list the versions/revisions the store has (for --package, "
                           "or every package name with -a alone) and exit")
  parser.add_argument("-o", "--output", default="Makefile", help="output file, - for stdout")
  parser.add_argument("--outdir", metavar="DIR",
                      help="install into DIR instead of the directory make runs in; "
                           "the Makefile is written there too unless -o says otherwise")
  parser.add_argument("--store", default=DEFAULT_STORE,
                      help="TARS root: an https:// URL or file:///path (default %(default)s)")
  parser.add_argument("-a", "--architecture",
                      help="architecture of the package to look up (with --package/--list)")
  args = parser.parse_args(argv)
  args.store = resolve_store(args.store, parser.error)

  if args.list or (args.package and not args.version and not args.hash):
    if not args.architecture:
      parser.error("listing needs -a/--architecture")
    if not args.package:
      for name in list_packages(args.store, args.architecture):
        print(name)
      return 0
    show_builds(args.store, args.architecture, args.package)
  if not args.source and not args.package and not args.hash:
    parser.error("give a package directory/tarball/URL, --package with --version, or --hash")

  install_dir = os.path.abspath(args.outdir or os.getcwd())
  if args.outdir:
    os.makedirs(args.outdir, exist_ok=True)
    if args.output == "Makefile":            # untouched default: keep it with the tree
      args.output = os.path.join(args.outdir, "Makefile")

  if args.hash and not args.version:
    if not args.architecture:
      parser.error("--hash needs -a/--architecture")
    url, name = hash_object(args.store, args.architecture, args.hash)
    if not url:
      raise SystemExit("error: nothing stored under hash %s for %s (or share) at %s"
                       % (args.hash, args.architecture, args.store))
    print("resolved %s -> %s" % (args.hash, url), file=sys.stderr)
    # Strip the .<arch>.tar.gz suffix: that is how the Makefile names downloads.
    local = re.sub(r"\.[^.]+\.tar\.gz$", ".tar.gz", name)
    args.source = (fetch_tarball(url, install_dir, local)
                   if url.startswith(("http://", "https://")) else url[len("file://"):])
  elif args.package:
    if not args.architecture:
      parser.error("--package needs -a/--architecture")
    revision, pkg_hash = resolve_build(args.store, args.architecture, args.package,
                                       args.version, args.revision)
    ver_rev = "%s-%s" % (args.version, revision) if revision else args.version
    # Already unpacked here? Then read the graph from the tree and fetch nothing.
    args.source = installed_path(install_dir, args.architecture, args.package, ver_rev)
    if args.source:
      print("%s %s is already here; reading its dependency graph from the tree"
            % (args.package, ver_rev), file=sys.stderr)
    else:
      url = tarball_url(args.store, args.architecture, args.package,
                        args.version, revision, pkg_hash)
      # Fetch it once, into the Makefile's own download dir: make reuses it
      # instead of downloading the same bytes a second time.
      if url.startswith(("http://", "https://")):
        args.source = fetch_tarball(url, install_dir, "%s-%s.tar.gz" % (args.package, ver_rev))
      else:
        args.source = url[len("file://"):]
        if not os.path.isfile(args.source):
          raise SystemExit("error: %s not in the store at %s"
                           % (os.path.basename(args.source), args.store))

  meta = read_package(args.source)
  body = generate(meta, args.store, args.outdir)
  if args.output == "-":
    sys.stdout.write(body)
  else:
    with open(args.output, "w") as fh:
      fh.write(body)
    print("wrote %s" % args.output, file=sys.stderr)
  return 0


if __name__ == "__main__":
  sys.exit(main())
