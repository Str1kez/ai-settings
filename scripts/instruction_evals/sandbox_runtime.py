"""Container runtime boundary for the instruction-eval sandbox.

The sandbox talks to Docker only through ``ContainerRuntime``: tests use a fake
runtime and never need a Docker daemon. ``DockerRuntime`` is the only real
implementation and keeps container mounts, environment and secret forwarding
in one place.
"""

from __future__ import annotations

import abc
import json
import os
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


class ContainerRuntimeError(Exception):
    """The container runtime could not perform an operation."""


class ContainerTimeoutError(ContainerRuntimeError):
    """A container run exceeded its timeout and was removed."""


@dataclass(frozen=True)
class ImageMetadata:
    image_id: str
    labels: Mapping[str, str]


@dataclass(frozen=True)
class RunSpec:
    image_ref: str
    mounts: tuple[tuple[Path, str], ...]
    workdir: str
    command: tuple[str, ...]
    env: Mapping[str, str]
    secret_env: Mapping[str, str]
    timeout: float | None
    name: str


@dataclass(frozen=True)
class ContainerResult:
    returncode: int
    stdout: str
    stderr: str
    duration: float


def build_run_argv(spec: RunSpec, docker: str = "docker") -> list[str]:
    """Docker arguments for one container run.

    Non-secret env goes in as ``KEY=VALUE``. Secret env is passed by name only:
    the value travels in the docker client environment, never in argv.
    """
    overlap = set(spec.env) & set(spec.secret_env)
    if overlap:
        raise ContainerRuntimeError(f"env keys set twice: {', '.join(sorted(overlap))}")
    argv = [docker, "run", "--rm", "--init", "--name", spec.name, "--workdir", spec.workdir]
    for host, container in spec.mounts:
        argv.extend(["-v", f"{host}:{container}"])
    for key, value in sorted(spec.env.items()):
        argv.extend(["-e", f"{key}={value}"])
    for key in sorted(spec.secret_env):
        argv.extend(["-e", key])
    argv.append(spec.image_ref)
    argv.extend(spec.command)
    return argv


def _tail(text: str, limit: int = 2000) -> str:
    text = text.strip()
    return text if len(text) <= limit else "..." + text[-limit:]


class ContainerRuntime(abc.ABC):
    @abc.abstractmethod
    def build_image(self, context: Path, image_ref: str, build_args: Mapping[str, str]) -> None:
        """Build image_ref from context; build_args are Docker build arguments."""

    @abc.abstractmethod
    def image_inspect(self, image_ref: str) -> ImageMetadata | None:
        """Image id and labels, or None when the image does not exist."""

    @abc.abstractmethod
    def run(self, spec: RunSpec) -> ContainerResult:
        """Run one container, capturing output and cleaning it up afterwards."""


class DockerRuntime(ContainerRuntime):
    def __init__(self, docker: str = "docker") -> None:
        self._docker = docker

    def build_image(self, context: Path, image_ref: str, build_args: Mapping[str, str]) -> None:
        argv = [self._docker, "build", "-t", image_ref]
        for key, value in sorted(build_args.items()):
            argv.extend(["--build-arg", f"{key}={value}"])
        argv.append(str(context))
        try:
            result = subprocess.run(
                argv,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=600,
            )
        except subprocess.TimeoutExpired as exc:
            raise ContainerRuntimeError(f"docker build timed out for {image_ref}") from exc
        if result.returncode != 0:
            raise ContainerRuntimeError(f"docker build failed for {image_ref}: {_tail(result.stderr or result.stdout)}")

    def image_inspect(self, image_ref: str) -> ImageMetadata | None:
        try:
            result = subprocess.run(
                [self._docker, "image", "inspect", image_ref],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except subprocess.TimeoutExpired as exc:
            raise ContainerRuntimeError(f"docker image inspect timed out for {image_ref}") from exc
        if result.returncode != 0:
            message = (result.stderr or result.stdout).lower()
            if "no such image" in message or "no such object" in message or "not found" in message:
                return None
            raise ContainerRuntimeError(f"docker image inspect failed for {image_ref}: {_tail(result.stderr)}")
        try:
            payload: object = json.loads(result.stdout)
        except ValueError as exc:
            raise ContainerRuntimeError(f"docker image inspect returned invalid JSON for {image_ref}") from exc
        if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
            raise ContainerRuntimeError(f"docker image inspect returned no image for {image_ref}")
        item = payload[0]
        image_id = item.get("Id")
        if not isinstance(image_id, str):
            raise ContainerRuntimeError(f"docker image inspect returned no Id for {image_ref}")
        labels: dict[str, str] = {}
        config = item.get("Config")
        if isinstance(config, dict):
            raw_labels = config.get("Labels")
            if isinstance(raw_labels, dict):
                labels = {str(key): str(value) for key, value in raw_labels.items()}
        return ImageMetadata(image_id=image_id, labels=labels)

    def run(self, spec: RunSpec) -> ContainerResult:
        argv = build_run_argv(spec, docker=self._docker)
        client_env = os.environ.copy()
        client_env.update(spec.secret_env)
        started = time.monotonic()
        try:
            result = subprocess.run(
                argv,
                env=client_env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=spec.timeout,
            )
        except subprocess.TimeoutExpired as exc:
            cleanup_error: str | None = None
            try:
                self._remove_container(spec.name)
            except ContainerRuntimeError as cleanup_exc:
                cleanup_error = str(cleanup_exc)
            message = f"container {spec.name} timed out after {spec.timeout}s"
            if cleanup_error is not None:
                message += f"; container cleanup failed: {cleanup_error}"
            raise ContainerTimeoutError(message) from exc
        return ContainerResult(
            returncode=result.returncode,
            stdout=result.stdout,
            stderr=result.stderr,
            duration=time.monotonic() - started,
        )

    def _remove_container(self, name: str) -> None:
        try:
            result = subprocess.run(
                [self._docker, "rm", "-f", name],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
        except subprocess.TimeoutExpired as exc:
            raise ContainerRuntimeError(f"docker rm timed out for {name}") from exc
        except OSError as exc:
            raise ContainerRuntimeError(f"docker rm failed for {name}: {exc}") from exc
        if result.returncode != 0:
            raise ContainerRuntimeError(f"docker rm failed for {name}: {_tail(result.stderr or result.stdout)}")
