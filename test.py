import logging
import os
import re
import tempfile
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Tuple
from unittest.mock import MagicMock, patch

import pytest
import requests

from main import (
    DOCKERFILE,
    GO_MOD_FILE,
    GOLANG_IMAGE_MIRRORS_ENV,
    HTTP_RETRY_ATTEMPTS,
    HTTP_RETRY_MAX_DELAY_SECONDS,
    DigestResolutionError,
    configure_logging,
    get_go_version_from_mod_file,
    get_golang_image_digest,
    get_latest_go_version,
    main,
    registry_session,
    update_go_version_in_directory,
    update_go_version_in_mod_file,
)

GO_VERSIONS_URL = "https://mocked-url.com"
TEST_NESTED_DOCKERFILE = "test/testdata/" + DOCKERFILE
logging.basicConfig(level=logging.INFO)


def read_version_from_file(filepath: str, pattern: str) -> str:
    try:
        with open(filepath, "r") as file:
            matches = re.findall(pattern, file.read())
            if matches:
                logging.info(f"Extracted version: {matches[0]} from {filepath}")
                return matches[0]
    except FileNotFoundError:
        logging.error(f"File not found: {filepath}")
    except Exception as e:
        logging.error(f"An error occurred: {e}")


def setup_file_with_version(filepath: str, content: str):
    directory = os.path.dirname(filepath)

    if not os.path.exists(directory) and directory != "":
        os.makedirs(directory)

    with open(filepath, "w") as file:
        file.write(content)
        logging.info(f"Created {filepath} with content:\n{content}")


def setup_file_with_version_and_test(self: any, filepath: str):
    setup_file_with_version(filepath, "FROM golang:4.2.0\nsome line\n")
    main()
    self.assertEqual(
        read_version_from_file(filepath, r"FROM\sgolang:(\d+\.\d+\.?\d+?)"),
        f"{self.latest_major}.{self.latest_minor}.{self.latest_patch}",
    )


def cleanup_files(*filepaths):
    for filepath in filepaths:
        try:
            if os.path.exists(filepath):
                os.remove(filepath)
                logging.info(f"Removed file: {filepath}")
        except Exception as e:
            pytest.fail(f"Error removing file {filepath}: {e}")


class TestUpdateGolangVersionInGoModFile(unittest.TestCase):
    latest_major, latest_minor, latest_patch = get_latest_go_version()

    def tearDown(self):
        cleanup_files(GO_MOD_FILE)

    def test_update_golang_version_major_minor_patch(self):
        setup_file_with_version(
            GO_MOD_FILE,
            "module github.com/030/gomod-go-version-updater-action\n\ngo 1.2.3\n",
        )
        main()
        self.assertEqual(
            read_version_from_file(GO_MOD_FILE, r"\d+\.\d+\.?\d+?"),
            f"{self.latest_major}.{self.latest_minor}.{self.latest_patch}",
        )

    def test_update_golang_version_major_minor(self):
        setup_file_with_version(
            GO_MOD_FILE,
            "module github.com/030/gomod-go-version-updater-action\n\ngo 4.2\n",
        )
        main()
        self.assertEqual(
            read_version_from_file(GO_MOD_FILE, r"\d+\.\d+\.?\d+?"),
            f"{self.latest_major}.{self.latest_minor}",
        )

    def test_update_golang_version_major(self):
        setup_file_with_version(GO_MOD_FILE, "module example\n\ngo 42\n")
        with pytest.raises(
            ValueError, match="No Go version defined in file: .*go.mod"
        ):
            main()


class TestConfigureLogging(unittest.TestCase):
    @patch("logging.basicConfig")
    def test_lower_case_level(self, mock_basic_config):
        configure_logging("debug")
        self.assertEqual(mock_basic_config.call_args.kwargs["level"], "DEBUG")

    @patch("logging.basicConfig")
    def test_invalid_level(self, mock_basic_config):
        with self.assertRaises(SystemExit) as e:
            configure_logging("verbose")
        self.assertIn("Invalid log level 'VERBOSE'", str(e.exception.code))
        mock_basic_config.assert_not_called()


class TestGetLatestGoVersion(unittest.TestCase):
    @patch("requests.get")
    def test_successful_fetch(self, mock_get):
        mock_get.return_value = MagicMock(
            json=lambda: [{"version": "go1.18.3"}], status_code=200
        )
        major, minor, patch = get_latest_go_version()
        self.assertEqual((major, minor, patch), ("1", "18", "3"))

    @patch("requests.get")
    def test_non_matching_version_format(self, mock_get):
        mock_get.return_value = MagicMock(
            json=lambda: [{"version": "invalid_version"}], status_code=200
        )
        self.assertEqual(get_latest_go_version(), ("", "", ""))

    @patch("requests.get")
    def test_http_error(self, mock_get):
        mock_get.side_effect = requests.exceptions.RequestException(
            "Network error"
        )
        with self.assertRaises(SystemExit):
            get_latest_go_version()


class TestUpdateGolangVersionInDockerfile(unittest.TestCase):
    latest_major, latest_minor, latest_patch = get_latest_go_version()

    def tearDown(self):
        cleanup_files(DOCKERFILE)
        cleanup_files(TEST_NESTED_DOCKERFILE)

    def test_update_version_in_dockerfile_major_minor_patch(self):
        setup_file_with_version_and_test(self, DOCKERFILE)

    def test_update_version_in_nested_dockerfile_major_minor_patch(self):
        setup_file_with_version_and_test(self, TEST_NESTED_DOCKERFILE)


class TestGetGoVersionFromModFile(unittest.TestCase):
    def test_get_go_version_success_with_patch_version(self):
        # Prepare go.mod file
        mod_file = tempfile.NamedTemporaryFile()
        mod_file.write(b"module example\n\ngo 1.2.3\n")
        mod_file.flush()

        result = get_go_version_from_mod_file(mod_file.name)
        self.assertEqual(result, ("1.2.3", True))

    def test_get_go_version_success_without_patch_version(self):
        # Prepare go.mod file
        mod_file = tempfile.NamedTemporaryFile()
        mod_file.write(b"module example\n\ngo 1.2\n")
        mod_file.flush()

        result = get_go_version_from_mod_file(mod_file.name)
        self.assertEqual(result, ("1.2", False))

    def test_get_go_version_ignores_comments(self):
        mod_file = tempfile.NamedTemporaryFile()
        mod_file.write(
            b"module example\n\n// needs go 1.21 features\ngo 1.22.1\n"
        )
        mod_file.flush()

        result = get_go_version_from_mod_file(mod_file.name)
        self.assertEqual(result, ("1.22.1", True))

    def test_get_go_version_missing_file(self):
        self.assertRaises(
            FileNotFoundError, get_go_version_from_mod_file, "nonexistent_file"
        )

    def test_invalid_file_content(self):
        # Prepare go.mod file
        mod_file = tempfile.NamedTemporaryFile()
        mod_file.write(b"module example\n")
        mod_file.flush()

        self.assertRaises(
            ValueError, get_go_version_from_mod_file, mod_file.name
        )


class TestUpdateGoVersionInModFile(unittest.TestCase):
    def test_update_go_version_in_mod_file_with_patch(self):
        # Prepare go.mod file
        mod_file = tempfile.NamedTemporaryFile()
        mod_file.write(b"module example\n\ngo 1.2.3\n")
        mod_file.flush()

        # Execute the updater
        update_go_version_in_mod_file(mod_file.name, "1.2.3", "1.2.4")

        # Verify the result
        with open(mod_file.name, "r") as file:
            content = file.read()
            self.assertIn("go 1.2.4", content)

    def test_update_go_version_in_mod_file_without_patch(self):
        # Prepare go.mod file
        mod_file = tempfile.NamedTemporaryFile()
        mod_file.write(b"module example\n\ngo 1.2\n")
        mod_file.flush()

        # Execute the updater
        update_go_version_in_mod_file(mod_file.name, "1.2", "1.4")

        # Verify the result
        with open(mod_file.name, "r") as file:
            content = file.read()
            self.assertIn("go 1.4", content)

    def test_update_go_version_in_mod_file_ignores_other_lines(self):
        mod_file = tempfile.NamedTemporaryFile()
        mod_file.write(
            b"module example\n\n// needs go 1.21 features\ngo 1.22.1\n\n"
            b"toolchain go1.22.1\n"
        )
        mod_file.flush()

        update_go_version_in_mod_file(mod_file.name, "1.22.1", "1.25.3")

        with open(mod_file.name, "r") as file:
            self.assertEqual(
                file.read(),
                "module example\n\n// needs go 1.21 features\ngo 1.25.3\n\n"
                "toolchain go1.22.1\n",
            )

    def test_update_go_version_in_mod_file_missing_file(self):
        with patch("logging.info") as mock_logging:
            update_go_version_in_mod_file("nonexistent_file", "1.2", "1.4")
            mock_logging.assert_called_with("File not found: nonexistent_file")

    def test_update_go_version_in_mod_file_already_current(self):
        mod_file = tempfile.NamedTemporaryFile()
        mod_file.write(b"module example\n\ngo 1.2.3\n")
        mod_file.flush()

        with patch("logging.info") as mock_logging:
            update_go_version_in_mod_file(mod_file.name, "1.2.3", "1.2.3")
            mock_logging.assert_not_called()


class TestUpdateGoVersionInDirectory(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_update_go_version_in_directory(self):
        # Prepare go.mod files:
        # .
        # ├── go.mod
        # └── somewhere
        #     ├── else
        #     │   └── go.mod
        #     └── go.mod
        somewhere = os.path.join(self.temp_dir.name, "somewhere")
        somewhere_path = Path(somewhere)
        somewhere_path.mkdir(parents=False)
        else_path = Path(os.path.join(somewhere, "else"))
        else_path.mkdir(parents=False)
        mod_file1 = {
            "path": os.path.join(self.temp_dir.name, GO_MOD_FILE),
            "version": "1.2.3",
        }
        mod_file2 = {
            "path": os.path.join(somewhere_path, GO_MOD_FILE),
            "version": "1.2.3",
        }
        mod_file3 = {
            "path": os.path.join(else_path, GO_MOD_FILE),
            "version": "1.2",
        }
        for mod_file in [mod_file1, mod_file2, mod_file3]:
            with open(mod_file["path"], "w") as fp:
                fp.write(f"module example\n\ngo {mod_file['version']}\n")

        # Execute the updater
        update_go_version_in_directory("1", "2", "4", self.temp_dir.name)

        # Verify the result
        for mod_file in [mod_file1, mod_file2, mod_file3]:
            result = get_go_version_from_mod_file(mod_file["path"])
            if mod_file["version"].count(".") == 2:
                self.assertEqual(result, ("1.2.4", True))
            else:
                self.assertEqual(result, ("1.2", False))


OLD_DIGEST = "sha256:" + "3" * 64
NEW_DIGEST = "sha256:" + "4" * 64
MIRROR_DIGEST = "sha256:" + "5" * 64


def manifest_response(
    status_code: int, digest: str = "", retry_after: str = ""
):
    response = MagicMock(status_code=status_code)
    response.headers = {}
    if digest:
        response.headers["Docker-Content-Digest"] = digest
    if retry_after:
        response.headers["Retry-After"] = retry_after
    return response


def read_file(filepath: str) -> str:
    with open(filepath, "r") as file:
        return file.read()


class TestGetGolangImageDigest(unittest.TestCase):
    def setUp(self):
        get_golang_image_digest.cache_clear()

    @patch("requests.Session.head")
    @patch("requests.Session.get")
    def test_digest_from_header(self, mock_get, mock_head):
        mock_get.return_value = MagicMock(json=lambda: {"token": "a-token"})
        mock_head.return_value = manifest_response(200, NEW_DIGEST)

        self.assertEqual(get_golang_image_digest("1.2.4-alpine"), NEW_DIGEST)

        url = mock_head.call_args.args[0]
        self.assertTrue(url.endswith("/library/golang/manifests/1.2.4-alpine"))
        headers = mock_head.call_args.kwargs["headers"]
        self.assertEqual(headers["Authorization"], "Bearer a-token")

    @patch("requests.Session.head")
    @patch("requests.Session.get")
    def test_a_missing_or_malformed_header_aborts(self, mock_get, mock_head):
        mock_get.return_value = MagicMock(json=lambda: {"token": "a-token"})
        for digest in ("", "not-a-digest"):
            get_golang_image_digest.cache_clear()
            mock_head.return_value = manifest_response(200, digest)

            with pytest.raises(
                DigestResolutionError,
                match="no valid Docker-Content-Digest header",
            ):
                get_golang_image_digest("1.2.4")

    @patch("requests.Session.head")
    @patch("requests.Session.get")
    def test_redirects_are_followed(self, mock_get, mock_head):
        mock_get.return_value = MagicMock(json=lambda: {"token": "a-token"})
        mock_head.return_value = manifest_response(200, NEW_DIGEST)

        get_golang_image_digest("1.2.4")

        self.assertTrue(mock_head.call_args.kwargs["allow_redirects"])

    @patch("requests.Session.head")
    @patch("requests.Session.get")
    def test_unpublished_tag(self, mock_get, mock_head):
        mock_get.return_value = MagicMock(json=lambda: {"token": "a-token"})
        mock_head.return_value = manifest_response(404)

        with pytest.raises(DigestResolutionError, match="does not exist"):
            get_golang_image_digest("1.2.4-alpine")

    @patch("requests.Session.get")
    def test_registry_error(self, mock_get):
        mock_get.side_effect = requests.exceptions.RequestException("boom")

        with pytest.raises(DigestResolutionError, match="could not resolve"):
            get_golang_image_digest("1.2.4-alpine")

    @patch("requests.Session.get")
    def test_a_token_response_without_a_token(self, mock_get):
        mock_get.return_value = MagicMock(json=lambda: {})

        with pytest.raises(DigestResolutionError, match="could not resolve"):
            get_golang_image_digest("1.2.4-alpine")

    @patch("requests.Session.head")
    @patch("requests.Session.get")
    def test_digest_is_resolved_once_per_tag(self, mock_get, mock_head):
        mock_get.return_value = MagicMock(json=lambda: {"token": "a-token"})
        mock_head.return_value = manifest_response(200, NEW_DIGEST)

        get_golang_image_digest("1.2.4-alpine")
        get_golang_image_digest("1.2.4-alpine")

        mock_head.assert_called_once()


@contextmanager
def scripted_registry(*replies: Tuple[int, Dict[str, str]]):
    """Serve `replies` in order on localhost, repeating the last one."""
    calls: List[str] = []

    class Handler(BaseHTTPRequestHandler):
        def reply(self):
            calls.append(self.command)
            status, headers = replies[min(len(calls), len(replies)) - 1]
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_HEAD = reply

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", calls
    finally:
        server.shutdown()
        server.server_close()


def local_registry_session() -> requests.Session:
    # The registry is only reached over https; mount the same retrying adapter
    # for the plain http test server.
    session = registry_session()
    session.mount("http://", session.get_adapter("https://"))
    return session


@patch("time.sleep")
class TestRegistryRetries(unittest.TestCase):
    """A blip on Docker Hub must not cost the whole run, including `go.mod`."""

    def test_a_rate_limited_request_is_retried(self, mock_sleep):
        with scripted_registry((429, {"Retry-After": "7"}), (200, {})) as (
            url,
            calls,
        ):
            response = local_registry_session().head(url)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls, ["HEAD", "HEAD"])
        mock_sleep.assert_called_once_with(7.0)

    def test_an_absurd_retry_after_is_capped(self, mock_sleep):
        with scripted_registry((429, {"Retry-After": "86400"}), (200, {})) as (
            url,
            _calls,
        ):
            local_registry_session().get(url)

        mock_sleep.assert_called_once_with(HTTP_RETRY_MAX_DELAY_SECONDS)

    def test_a_persistent_registry_error_gives_up(self, _mock_sleep):
        with scripted_registry((503, {})) as (url, calls):
            response = local_registry_session().get(url)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(len(calls), HTTP_RETRY_ATTEMPTS)

    def test_an_unpublished_tag_is_not_retried(self, mock_sleep):
        # A 404 means the image is not there, not that it might be next time.
        with scripted_registry((404, {})) as (url, calls):
            response = local_registry_session().head(url)

        self.assertEqual(response.status_code, 404)
        self.assertEqual(calls, ["HEAD"])
        mock_sleep.assert_not_called()


class TestUpdateDigestPinnedDockerfile(unittest.TestCase):
    latest_major, latest_minor, latest_patch = get_latest_go_version()

    def setUp(self):
        get_golang_image_digest.cache_clear()

    def tearDown(self):
        cleanup_files(DOCKERFILE, GO_MOD_FILE)

    @property
    def latest(self) -> str:
        return f"{self.latest_major}.{self.latest_minor}.{self.latest_patch}"

    @patch("requests.Session.head")
    @patch("main.get_registry_token", return_value="a-token")
    def test_tag_and_digest_are_bumped(self, _mock_token, mock_head):
        mock_head.return_value = manifest_response(200, NEW_DIGEST)
        setup_file_with_version(
            DOCKERFILE,
            f"FROM golang:1.2.3-alpine@{OLD_DIGEST} AS builder\n",
        )

        main()

        self.assertEqual(
            read_file(DOCKERFILE),
            f"FROM golang:{self.latest}-alpine@{NEW_DIGEST} AS builder\n",
        )
        self.assertTrue(
            mock_head.call_args.args[0].endswith(f"{self.latest}-alpine")
        )

    @patch("requests.Session.head")
    @patch("main.get_registry_token", return_value="a-token")
    def test_up_to_date_line_is_not_resolved(self, _mock_token, mock_head):
        content = f"FROM golang:{self.latest}-alpine@{OLD_DIGEST}\n"
        setup_file_with_version(DOCKERFILE, content)

        main()

        self.assertEqual(read_file(DOCKERFILE), content)
        mock_head.assert_not_called()

    @patch("requests.Session.head")
    @patch("main.get_registry_token", return_value="a-token")
    def test_nothing_is_written_when_the_digest_is_unresolvable(
        self, _mock_token, mock_head
    ):
        mock_head.return_value = manifest_response(404)
        dockerfile = f"FROM golang:1.2.3-alpine@{OLD_DIGEST}\n"
        go_mod = "module example\n\ngo 1.2.3\n"
        setup_file_with_version(DOCKERFILE, dockerfile)
        setup_file_with_version(GO_MOD_FILE, go_mod)

        with self.assertLogs(level="INFO") as logs:
            with pytest.raises(SystemExit):
                main()

        self.assertEqual(read_file(DOCKERFILE), dockerfile)
        self.assertEqual(read_file(GO_MOD_FILE), go_mod)
        # action.yml greps for this line to build the commit message.
        self.assertFalse(
            any("bump golang version" in line for line in logs.output)
        )

    def test_major_minor_tag_keeps_its_format(self):
        setup_file_with_version(DOCKERFILE, "FROM golang:1.2-alpine\n")

        main()

        self.assertEqual(
            read_file(DOCKERFILE),
            f"FROM golang:{self.latest_major}.{self.latest_minor}-alpine\n",
        )

    def test_platform_flag_is_supported(self):
        setup_file_with_version(
            DOCKERFILE,
            "FROM --platform=$BUILDPLATFORM golang:1.2.3 AS builder\n",
        )

        main()

        self.assertEqual(
            read_file(DOCKERFILE),
            f"FROM --platform=$BUILDPLATFORM golang:{self.latest} AS builder\n",
        )

    def test_official_docker_hub_prefixes_are_supported(self):
        setup_file_with_version(
            DOCKERFILE,
            "FROM docker.io/library/golang:1.2.3-alpine AS one\n"
            "FROM library/golang:1.2.3 AS two\n",
        )

        main()

        self.assertEqual(
            read_file(DOCKERFILE),
            f"FROM docker.io/library/golang:{self.latest}-alpine AS one\n"
            f"FROM library/golang:{self.latest} AS two\n",
        )

    def test_unrelated_and_unconfigured_golang_images_are_ignored(self):
        content = (
            "FROM registry.example.com/team/golang:1.23.4 AS custom\n"
            "FROM 123456789012.dkr.ecr.eu-central-1.amazonaws.com"
            "/docker-hub/library/golang:1.2.3-alpine AS unconfigured\n"
            "FROM my-golang:1.2.3-alpine AS suffix\n"
            "FROM registry.example.com/team/my-golang:1.2.3-alpine AS other\n"
        )
        setup_file_with_version(DOCKERFILE, content)

        main()

        self.assertEqual(read_file(DOCKERFILE), content)

    def test_configured_mirror_is_supported(self):
        mirror = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/docker-hub"
        setup_file_with_version(
            DOCKERFILE,
            f"FROM {mirror}/library/golang:1.2.3-alpine AS builder\n"
            f"FROM {mirror}/team/golang:1.2.3-alpine AS custom\n"
            "FROM scratch\n",
        )

        with patch.dict(os.environ, {GOLANG_IMAGE_MIRRORS_ENV: mirror}):
            main()

        self.assertEqual(
            read_file(DOCKERFILE),
            f"FROM {mirror}/library/golang:{self.latest}-alpine AS builder\n"
            f"FROM {mirror}/team/golang:1.2.3-alpine AS custom\n"
            "FROM scratch\n",
        )

    def test_configured_mirror_with_platform_and_port_is_supported(self):
        prefix = "registry.example.com:5000/docker-hub/library"
        setup_file_with_version(
            DOCKERFILE,
            f"FROM --platform=$BUILDPLATFORM {prefix}/golang:1.2.3-alpine\n",
        )

        with patch.dict(os.environ, {GOLANG_IMAGE_MIRRORS_ENV: f"{prefix}/"}):
            main()

        self.assertEqual(
            read_file(DOCKERFILE),
            f"FROM --platform=$BUILDPLATFORM {prefix}"
            f"/golang:{self.latest}-alpine\n",
        )

    @patch("requests.Session.head")
    @patch("main.get_registry_token", return_value="a-token")
    def test_mirror_digest_is_resolved_against_mirror_repository(
        self, _mock_token, mock_head
    ):
        mirror = "mirror.example.com/docker-hub"
        expected_upstream_url = (
            "https://registry-1.docker.io/v2/library/golang/manifests/"
            f"{self.latest}-alpine"
        )
        expected_mirror_url = (
            "https://mirror.example.com/v2/docker-hub/library/golang/manifests/"
            f"{self.latest}-alpine"
        )

        def fake_head(url, **_kwargs):
            if url == expected_upstream_url:
                return manifest_response(200, NEW_DIGEST)
            if url == expected_mirror_url:
                return manifest_response(200, MIRROR_DIGEST)
            return manifest_response(404)

        mock_head.side_effect = fake_head
        setup_file_with_version(
            DOCKERFILE,
            f"FROM golang:1.2.3-alpine@{OLD_DIGEST} AS upstream\n"
            f"FROM {mirror}/library/golang:1.2.3-alpine@{OLD_DIGEST} AS mirror\n",
        )

        with patch.dict(os.environ, {GOLANG_IMAGE_MIRRORS_ENV: mirror}):
            main()

        self.assertEqual(
            read_file(DOCKERFILE),
            f"FROM golang:{self.latest}-alpine@{NEW_DIGEST} AS upstream\n"
            f"FROM {mirror}/library/golang:{self.latest}-alpine@{MIRROR_DIGEST}"
            " AS mirror\n",
        )
        called_urls = [call.args[0] for call in mock_head.call_args_list]
        self.assertEqual(
            called_urls, [expected_upstream_url, expected_mirror_url]
        )

    @patch("requests.Session.head")
    @patch("requests.Session.get")
    def test_mirror_digest_follows_bearer_auth_challenge(
        self, mock_get, mock_head
    ):
        mirror = "mirror.example.com/docker-hub"
        expected_url = (
            "https://mirror.example.com/v2/docker-hub/library/golang/manifests/"
            f"{self.latest}-alpine"
        )
        challenge_response = manifest_response(401)
        challenge_response.headers["WWW-Authenticate"] = (
            'Bearer realm="https://auth.mirror.example.com/token",'
            'service="mirror.example.com",'
            'scope="repository:docker-hub/library/golang:pull"'
        )
        mock_head.side_effect = [
            challenge_response,
            manifest_response(200, MIRROR_DIGEST),
        ]
        mock_get.return_value = MagicMock(
            json=lambda: {"token": "mirror-token"}
        )
        setup_file_with_version(
            DOCKERFILE,
            f"FROM {mirror}/library/golang:1.2.3-alpine@{OLD_DIGEST}\n",
        )

        with patch.dict(os.environ, {GOLANG_IMAGE_MIRRORS_ENV: mirror}):
            main()

        self.assertEqual(
            read_file(DOCKERFILE),
            f"FROM {mirror}/library/golang:{self.latest}-alpine@{MIRROR_DIGEST}\n",
        )
        self.assertEqual(mock_head.call_args_list[0].args[0], expected_url)
        self.assertEqual(mock_head.call_args_list[1].args[0], expected_url)
        self.assertEqual(
            mock_head.call_args_list[1].kwargs["headers"]["Authorization"],
            "Bearer mirror-token",
        )
        self.assertEqual(
            mock_get.call_args.args[0], "https://auth.mirror.example.com/token"
        )

    @patch("requests.Session.head")
    def test_unauthenticated_private_mirror_aborts_before_writing(
        self, mock_head
    ):
        mirror = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/docker-hub"
        unauthorized = manifest_response(401)
        unauthorized.headers["WWW-Authenticate"] = 'Basic realm="ecr"'
        mock_head.return_value = unauthorized
        dockerfile = f"FROM {mirror}/library/golang:1.2.3-alpine@{OLD_DIGEST}\n"
        go_mod = "module example\n\ngo 1.2.3\n"
        setup_file_with_version(DOCKERFILE, dockerfile)
        setup_file_with_version(GO_MOD_FILE, go_mod)

        with patch.dict(os.environ, {GOLANG_IMAGE_MIRRORS_ENV: mirror}):
            with pytest.raises(SystemExit):
                main()

        self.assertEqual(read_file(DOCKERFILE), dockerfile)
        self.assertEqual(read_file(GO_MOD_FILE), go_mod)


if __name__ == "__main__":
    unittest.main()
