import logging
import os
import re
import sys
from functools import lru_cache
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

DOCKERFILE = "Dockerfile"
GO_MOD_FILE = "go.mod"
# Only the `go` directive itself, so that a comment such as
# `// needs go 1.21 features` is neither parsed nor rewritten.
GO_MOD_GO_VERSION_PATTERN = re.compile(
    r"^go[ \t]+(\d+)\.(\d+)(?:\.(\d+))?\S*", re.MULTILINE
)
GO_VERSIONS_URL = "https://go.dev/dl/?mode=json"
LOGGING_LEVEL = os.getenv(
    "GOMOD_GO_VERSION_UPDATER_ACTION_LOGGING_LEVEL", "INFO"
)
GOLANG_IMAGE_MIRRORS_ENV = (
    "GOMOD_GO_VERSION_UPDATER_ACTION_GOLANG_IMAGE_MIRRORS"
)

DOCKER_AUTH_URL = "https://auth.docker.io/token"
DOCKER_AUTH_SERVICE = "registry.docker.io"
DOCKER_REGISTRY_URL = "https://registry-1.docker.io"
GOLANG_IMAGE_REPOSITORY = "library/golang"
OFFICIAL_GOLANG_IMAGES = frozenset(
    {
        "golang",
        "library/golang",
        "docker.io/golang",
        "docker.io/library/golang",
        "index.docker.io/golang",
        "index.docker.io/library/golang",
        "registry-1.docker.io/golang",
        "registry-1.docker.io/library/golang",
    }
)
MANIFEST_MEDIA_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
MANIFEST_ACCEPT = ",".join(MANIFEST_MEDIA_TYPES)
HTTP_TIMEOUT = 30
HTTP_RETRY_ATTEMPTS = 3
HTTP_RETRY_BACKOFF_SECONDS = 2
HTTP_RETRY_MAX_DELAY_SECONDS = 60
# A shared GitHub runner IP regularly hits the anonymous Docker Hub pull rate
# limit. These statuses say "try again", not "this tag does not exist".
RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})

DIGEST_PATTERN = re.compile(r"sha256:[0-9a-f]{64}")
BEARER_CHALLENGE_PATTERN = re.compile(r"^Bearer\s+(.*)$", re.IGNORECASE)
AUTH_PARAM_PATTERN = re.compile(r'(\w+)="([^"]*)"')

# A `FROM [<registry>/]golang:<version><variant>[@sha256:<digest>]` line. The
# image path is checked against official Docker Hub Go references and any
# explicitly configured mirrors before rewriting. The variant (e.g. `-alpine`)
# and an optional digest pin are captured so that they survive - or, for the
# digest, get updated by - a version bump.
FROM_GOLANG_PATTERN = re.compile(
    r"(?P<prefix>FROM\s+(?:--\S+\s+)*)"
    r"(?P<image>(?:[^\s/]+/)*golang):"
    r"(?P<version>\d+\.\d+(?:\.\d+)?)"
    r"(?P<variant>[\w.\-]*)"
    r"(?:@sha256:(?P<digest>[0-9a-f]{64}))?"
)


class DigestResolutionError(Exception):
    """Raised when the digest of a golang image tag cannot be determined."""


def configure_logging(level: str = "INFO"):
    # basicConfig only accepts upper case names, e.g. DEBUG and not debug.
    level = level.upper()
    if level not in logging.getLevelNamesMapping():
        sys.exit(
            f"Invalid log level {level!r}; "
            "use DEBUG, INFO, WARNING, ERROR or CRITICAL"
        )
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(levelname)s - %(filename)s:%(lineno)d - %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def get_latest_go_version():
    try:
        response = requests.get(GO_VERSIONS_URL)
        response.raise_for_status()
        data = response.json()
        match = re.match(r"go(\d+)\.(\d+)\.(\d+)", data[0]["version"])
        return match.groups() if match else ("", "", "")
    except requests.RequestException as e:
        logging.error(f"Error fetching data from {GO_VERSIONS_URL}: {e}")
        sys.exit(1)


def get_go_version_from_mod_file(go_mod_file: str) -> Tuple[str, bool]:
    with open(go_mod_file, "r") as file:
        content = file.read()
        match = GO_MOD_GO_VERSION_PATTERN.search(content)
        if not match:
            raise ValueError(f"No Go version defined in file: {go_mod_file}")
        major, minor, patch = match.groups()
        version = f"{major}.{minor}" + (f".{patch}" if patch else "")
        return version, bool(patch)


def update_go_version_in_mod_file(
    go_mod_file: str, current_version: str, new_version: str
):
    # action.yml takes the pull request title from the first bump line, so an
    # up-to-date go.mod must not log a "from X to X" bump.
    if current_version == new_version:
        logging.debug(f"{go_mod_file} is already at {new_version}")
        return
    try:
        with open(go_mod_file, "r") as file:
            content = file.read()
        content = GO_MOD_GO_VERSION_PATTERN.sub(f"go {new_version}", content)
        with open(go_mod_file, "w") as file:
            file.write(content)
        logging.info(
            f"bump golang version from {current_version} to {new_version}"
        )
    except FileNotFoundError:
        logging.info(f"File not found: {go_mod_file}")


def update_go_version_in_directory(
    new_major: str,
    new_minor: str,
    new_patch: str,
    dir: str = "",
):
    if dir == "":
        dir = os.getcwd()
    for path in Path(dir).rglob(GO_MOD_FILE):
        logging.debug(f"Found go.mod file: {path}")
        current_version, has_patch = get_go_version_from_mod_file(str(path))
        new_major_minor = f"{new_major}.{new_minor}"
        if has_patch:
            update_go_version_in_mod_file(
                str(path),
                current_version,
                f"{new_major_minor}.{new_patch}",
            )
            continue
        update_go_version_in_mod_file(
            str(path), current_version, f"{new_major_minor}"
        )


def registry_session() -> requests.Session:
    """Return a session that retries transient registry failures.

    Without this a single rate limited or dropped request aborts the whole run,
    so `go.mod` would not be bumped either. A 404 is not transient and is
    returned to the caller untouched.
    """
    retries = Retry(
        total=HTTP_RETRY_ATTEMPTS - 1,
        backoff_factor=HTTP_RETRY_BACKOFF_SECONDS,
        status_forcelist=RETRYABLE_STATUS_CODES,
        retry_after_max=HTTP_RETRY_MAX_DELAY_SECONDS,
        raise_on_status=False,
    )
    session = requests.Session()
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


REGISTRY_SESSION = registry_session()


def parse_golang_image_mirrors(raw: str) -> Tuple[str, ...]:
    mirrors: List[str] = []
    for entry in re.split(r"[\n,]", raw):
        mirror = entry.strip().rstrip("/")
        if mirror:
            mirrors.append(mirror)
    return tuple(mirrors)


def get_golang_image_mirrors() -> Tuple[str, ...]:
    return parse_golang_image_mirrors(os.getenv(GOLANG_IMAGE_MIRRORS_ENV, ""))


def is_allowed_golang_image(image: str, mirrors: Tuple[str, ...] = ()) -> bool:
    if image in OFFICIAL_GOLANG_IMAGES:
        return True
    for mirror in mirrors:
        if mirror.endswith("/golang"):
            if image == mirror:
                return True
        elif image in (f"{mirror}/golang", f"{mirror}/library/golang"):
            return True
    return False


def resolve_image_registry(image: str) -> Tuple[str, str]:
    if image in OFFICIAL_GOLANG_IMAGES:
        return DOCKER_REGISTRY_URL, GOLANG_IMAGE_REPOSITORY
    if "/" not in image:
        raise DigestResolutionError(
            f"cannot determine registry for image {image!r}"
        )
    registry, repository = image.split("/", 1)
    return f"https://{registry}", repository


def get_registry_token(repository: str) -> str:
    response = REGISTRY_SESSION.get(
        DOCKER_AUTH_URL,
        params={
            "service": DOCKER_AUTH_SERVICE,
            "scope": f"repository:{repository}:pull",
        },
        timeout=HTTP_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()["token"]


def get_bearer_token_from_challenge(www_authenticate: str) -> str:
    challenge = BEARER_CHALLENGE_PATTERN.match(www_authenticate.strip())
    if not challenge:
        raise DigestResolutionError(
            "registry requires authentication without a Bearer challenge"
        )
    params = dict(AUTH_PARAM_PATTERN.findall(challenge.group(1)))
    realm = params.pop("realm", "")
    if not realm.startswith("https://"):
        raise DigestResolutionError(f"unsupported Bearer auth realm: {realm!r}")
    token_params = {
        k: v for k, v in params.items() if k in ("service", "scope")
    }
    response = REGISTRY_SESSION.get(
        realm,
        params=token_params,
        timeout=HTTP_TIMEOUT,
    )
    response.raise_for_status()
    body = response.json()
    token = body.get("token") or body.get("access_token")
    if not token:
        raise KeyError("token")
    return str(token)


@lru_cache(maxsize=None)
def get_golang_image_digest(tag: str, image: str = "golang") -> str:
    """Return the digest that `<image>:<tag>` currently resolves to.

    Docker resolves a `tag@digest` reference by digest and ignores the tag, so a
    stale pin silently keeps the old image around after a version bump.
    """
    registry_url, repository = resolve_image_registry(image)
    url = f"{registry_url}/v2/{repository}/manifests/{tag}"
    try:
        headers = {"Accept": MANIFEST_ACCEPT}
        is_docker_hub = (
            registry_url == DOCKER_REGISTRY_URL
            and repository == GOLANG_IMAGE_REPOSITORY
        )
        if is_docker_hub:
            token = get_registry_token(GOLANG_IMAGE_REPOSITORY)
            headers["Authorization"] = f"Bearer {token}"
        response = REGISTRY_SESSION.head(
            url,
            headers=headers,
            allow_redirects=True,
            timeout=HTTP_TIMEOUT,
        )
        if not is_docker_hub and response.status_code == 401:
            www_authenticate = response.headers.get("WWW-Authenticate", "")
            token = get_bearer_token_from_challenge(www_authenticate)
            headers["Authorization"] = f"Bearer {token}"
            response = REGISTRY_SESSION.head(
                url,
                headers=headers,
                allow_redirects=True,
                timeout=HTTP_TIMEOUT,
            )
        if response.status_code == 404:
            raise DigestResolutionError(
                f"{image}:{tag} does not exist in the registry (yet)"
            )
        response.raise_for_status()
        digest = response.headers.get("Docker-Content-Digest", "")
        if not DIGEST_PATTERN.fullmatch(digest):
            raise DigestResolutionError(
                f"{image}:{tag} returned no valid Docker-Content-Digest header"
            )
    except (requests.RequestException, KeyError) as e:
        # A KeyError means the auth response carried no token.
        raise DigestResolutionError(
            f"could not resolve the digest of {image}:{tag}: {e}"
        ) from e
    logging.debug(f"{image}:{tag} resolves to {digest}")
    return digest


def update_dockerfile_version_in_directory(
    new_major: str,
    new_minor: str,
    new_patch: str,
    mirrors: Optional[Tuple[str, ...]] = None,
):
    if mirrors is None:
        mirrors = get_golang_image_mirrors()
    # Render every Dockerfile before writing any of them, so that an
    # unresolvable digest leaves the whole repository untouched instead of
    # producing a half updated one.
    rendered: Dict[str, Tuple[str, List[str]]] = {}
    for root, _, files in os.walk(os.getcwd()):
        for file in files:
            if file == DOCKERFILE:
                dockerfile_path = os.path.join(root, file)
                update = render_dockerfile_update(
                    dockerfile_path,
                    new_major,
                    new_minor,
                    new_patch,
                    mirrors=mirrors,
                )
                if update is not None:
                    rendered[dockerfile_path] = update

    for dockerfile_path, (content, bumps) in rendered.items():
        with open(dockerfile_path, "w") as dockerfile:
            dockerfile.write(content)
        # Only announce a bump once it is on disk: action.yml greps these lines
        # to build the commit message and the pull request title.
        for bump in bumps:
            logging.info(bump)
        logging.info(
            f"Updated {dockerfile_path} to version "
            f"{new_major}.{new_minor}.{new_patch}"
        )


def render_dockerfile_update(
    dockerfile_path: str,
    new_major: str,
    new_minor: str,
    new_patch: str,
    mirrors: Tuple[str, ...],
) -> Optional[Tuple[str, List[str]]]:
    """Return the new content of a Dockerfile and the bumps it contains.

    Returns None when nothing changes. Nothing is written here, so that an
    unresolvable digest can abort the run before any file is touched.
    """
    with open(dockerfile_path, "r") as file:
        lines = file.readlines()

    updated_lines = []
    bumps: List[str] = []
    for line in lines:
        match = FROM_GOLANG_PATTERN.search(line)
        if not match:
            updated_lines.append(line)
            continue

        image_ref = match.group("image")
        if not is_allowed_golang_image(image_ref, mirrors):
            updated_lines.append(line)
            continue

        version = match.group("version")
        variant = match.group("variant")
        new_version = (
            f"{new_major}.{new_minor}.{new_patch}"
            if version.count(".") == 2
            else f"{new_major}.{new_minor}"
        )
        if version == new_version:
            updated_lines.append(line)
            continue

        image = f"{match.group('prefix')}{image_ref}:{new_version}{variant}"
        if match.group("digest"):
            image += f"@{get_golang_image_digest(f'{new_version}{variant}', image_ref)}"
        updated_lines.append(
            line[: match.start()] + image + line[match.end() :]
        )
        bumps.append(f"bump golang version from {version} to {new_version}")

    return ("".join(updated_lines), bumps) if bumps else None


def main():
    configure_logging(LOGGING_LEVEL)
    latest_major, latest_minor, latest_patch = get_latest_go_version()

    try:
        update_dockerfile_version_in_directory(
            latest_major, latest_minor, latest_patch
        )
    except DigestResolutionError as e:
        logging.error(f"{e}; no files have been modified")
        sys.exit(1)

    update_go_version_in_directory(latest_major, latest_minor, latest_patch)


if __name__ == "__main__":
    main()
