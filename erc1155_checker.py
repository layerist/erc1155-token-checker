#!/usr/bin/env python3
"""
ERC-1155 balance checker v5.

Improvements over the previous version:
- Web3.py 6/7 compatible API usage
- Multiple RPC endpoints with health-aware failover and cooldowns
- Fixed snapshot support that is safe across --resume runs
- Resume is bound to the exact contract / chain / token set / block
- Adaptive ERC-1155 balanceOfBatch splitting with balanceOf fallback
- Built-in minimal ABI, optional external ABI validation
- Deterministic token ordering and duplicate removal
- Invalid-wallet reporting
- JSONL metadata and per-row scan identity
- Better final statistics, including total token units found
- Concurrent wallet scanning with thread-safe RPC rotation
- Adaptive batch-size learning across wallets
- Cached contract objects per RPC endpoint
- Fast abort of deterministic RPC errors before pointless failover retries
- Rate-limit errors treated as transient rather than batch-size failures
- Resume records checked for consistent balances and token counts
- Contract bytecode checked at the selected historical/snapshot block
- Strict balance validation and resume token-set verification
- Safer output path checks and nonzero exit status for incomplete scans
- Cooldown-safe concurrent RPC failover and cancellable retry waits
- Non-destructive resume validation and conflicting-success detection
- Read-only RPC queries only; no transactions or signing

The script never needs private keys and never sends transactions.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import random
import re
import shutil
import sys
import time
import threading
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Sequence, TypeVar
from urllib.parse import urlsplit

from dotenv import load_dotenv
from web3 import Web3
from web3.exceptions import BadFunctionCallOutput, ContractLogicError

T = TypeVar("T")
LOG = logging.getLogger("erc1155_checker")

DEFAULT_RPC = "https://polygon-rpc.com/"
DEFAULT_CHAIN_ID = 137
DEFAULT_CHUNK_SIZE = 200
DEFAULT_RETRIES = 3
DEFAULT_RETRY_SLEEP = 0.5
DEFAULT_TIMEOUT = 20
DEFAULT_RPC_COOLDOWN = 2.0
DEFAULT_WORKERS = 4
MAX_RPC_COOLDOWN = 30.0
MAX_UINT256 = (1 << 256) - 1
JSONL_SCHEMA = 2
HTTP_URL_PATTERN = re.compile(r"https?://[^\s\'\"<>]+", re.IGNORECASE)

MINIMAL_ERC1155_ABI: list[dict[str, Any]] = [
    {
        "inputs": [
            {"internalType": "address", "name": "account", "type": "address"},
            {"internalType": "uint256", "name": "id", "type": "uint256"},
        ],
        "name": "balanceOf",
        "outputs": [{"internalType": "uint256", "name": "", "type": "uint256"}],
        "stateMutability": "view",
        "type": "function",
    },
    {
        "inputs": [
            {"internalType": "address[]", "name": "accounts", "type": "address[]"},
            {"internalType": "uint256[]", "name": "ids", "type": "uint256[]"},
        ],
        "name": "balanceOfBatch",
        "outputs": [{"internalType": "uint256[]", "name": "", "type": "uint256[]"}],
        "stateMutability": "view",
        "type": "function",
    },
]


@dataclass
class RpcEndpoint:
    url: str
    w3: Web3
    chain_id: int
    failures: int = 0
    cooldown_until: float = 0.0
    successes: int = 0
    contracts: dict[str, Any] = field(default_factory=dict)
    failure_generation: int = 0


@dataclass(frozen=True)
class ResumeState:
    completed_wallets: set[str]
    metadata: dict[str, Any] | None


class RpcPool:
    def __init__(
        self,
        urls: Sequence[str],
        *,
        timeout: int,
        expected_chain_id: int | None,
        retries: int,
        retry_sleep: float,
        cooldown_base: float,
    ) -> None:
        self.retries = retries
        self.retry_sleep = retry_sleep
        self.cooldown_base = cooldown_base
        self._endpoints: list[RpcEndpoint] = []
        self._endpoint_by_web3_id: dict[int, RpcEndpoint] = {}
        self._index = 0
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self._cancelled = threading.Event()

        for url in unique_preserving_order(urls):
            try:
                parsed = urlsplit(url)
                if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                    raise ValueError("RPC URL must be an absolute HTTP or HTTPS URL")
                # Accessing port also rejects malformed port numbers.
                _ = parsed.port
                provider = Web3.HTTPProvider(url, request_kwargs={"timeout": timeout})
                w3 = Web3(provider)
                # A successful chain-ID/block query already proves connectivity.
                # web3_clientVersion (used by is_connected) is blocked by some RPCs.
                chain_id = int(w3.eth.chain_id)
                if expected_chain_id is not None and chain_id != expected_chain_id:
                    raise ValueError(
                        f"unexpected chain ID {chain_id}, expected {expected_chain_id}"
                    )
                block = int(w3.eth.block_number)
                endpoint = RpcEndpoint(url=url, w3=w3, chain_id=chain_id)
                self._endpoints.append(endpoint)
                self._endpoint_by_web3_id[id(w3)] = endpoint
                LOG.info(
                    "RPC ready: %s | chain=%s | block=%s",
                    redact_url(url),
                    chain_id,
                    block,
                )
            except Exception as exc:
                LOG.warning("RPC unavailable: %s | %s", redact_url(url), compact_error(exc))

        if not self._endpoints:
            raise ConnectionError("No usable RPC endpoints")

        chain_ids = {endpoint.chain_id for endpoint in self._endpoints}
        if len(chain_ids) != 1:
            raise ValueError(f"RPC endpoints disagree on chain ID: {sorted(chain_ids)}")

    @property
    def chain_id(self) -> int:
        return self._endpoints[0].chain_id

    def cancel(self) -> None:
        """Wake retrying workers and prevent further RPC attempts."""
        with self._condition:
            self._cancelled.set()
            self._condition.notify_all()

    def _next_ready_endpoint(self) -> tuple[RpcEndpoint, int]:
        with self._condition:
            while True:
                if self._cancelled.is_set():
                    raise ScanCancelled("Scan cancelled")
                now = time.monotonic()
                count = len(self._endpoints)

                for offset in range(count):
                    index = (self._index + offset) % count
                    endpoint = self._endpoints[index]
                    if endpoint.cooldown_until <= now:
                        self._index = (index + 1) % count
                        return endpoint, endpoint.failure_generation

                earliest = min(self._endpoints, key=lambda item: item.cooldown_until)
                sleep_for = max(0.0, earliest.cooldown_until - now)
                # A concurrent request can make an endpoint ready sooner.
                self._condition.wait(timeout=sleep_for)

    def _mark_success(self, endpoint: RpcEndpoint, generation: int) -> None:
        with self._condition:
            endpoint.successes += 1
            # A request started before a more recent failure must not clear
            # that failure's cooldown merely because it finished later.
            if endpoint.failure_generation == generation:
                endpoint.failures = 0
                endpoint.cooldown_until = 0.0
                self._condition.notify_all()

    def _mark_failure(self, endpoint: RpcEndpoint) -> None:
        with self._condition:
            endpoint.failures += 1
            endpoint.failure_generation += 1
            exponent = min(endpoint.failures - 1, 6)
            cooldown = min(self.cooldown_base * (2**exponent), MAX_RPC_COOLDOWN)
            endpoint.cooldown_until = time.monotonic() + cooldown
            self._condition.notify_all()

    def call(
        self,
        fn: Callable[[Web3], T],
        description: str,
        *,
        retryable: Callable[[BaseException], bool] | None = None,
    ) -> T:
        last_error: Exception | None = None
        should_retry = True
        attempts = max(1, self.retries) * len(self._endpoints)

        for attempt in range(1, attempts + 1):
            endpoint, generation = self._next_ready_endpoint()
            try:
                result = fn(endpoint.w3)
                self._mark_success(endpoint, generation)
                return result
            except Exception as exc:
                last_error = exc

                should_retry = True if retryable is None else bool(retryable(exc))
                if should_retry:
                    self._mark_failure(endpoint)
                else:
                    LOG.debug(
                        "%s produced a deterministic/non-retryable error via %s: %s",
                        description,
                        redact_url(endpoint.url),
                        compact_error(exc),
                    )
                    break

                LOG.warning(
                    "%s failed via %s (%s/%s): %s",
                    description,
                    redact_url(endpoint.url),
                    attempt,
                    attempts,
                    compact_error(exc),
                )
                # Try available fallback RPCs immediately; back off only
                # after a complete round of attempts.
                if attempt < attempts and attempt % len(self._endpoints) == 0:
                    rounds = (attempt - 1) // len(self._endpoints)
                    delay = self.retry_sleep * (2 ** min(rounds, 6))
                    if delay > 0:
                        wait = delay + random.uniform(0, min(0.25, delay / 2 + 0.01))
                        if self._cancelled.wait(wait):
                            raise ScanCancelled("Scan cancelled")

        raise RpcCallError(
            f"{description} failed: {compact_error(last_error)}",
            retryable=should_retry,
        ) from last_error

    def get_contract(self, w3: Web3, address: str, abi: list[dict[str, Any]]):
        endpoint = self._endpoint_by_web3_id.get(id(w3))
        if endpoint is None:
            return w3.eth.contract(address=address, abi=abi)

        key = address.lower()
        with self._lock:
            contract = endpoint.contracts.get(key)
            if contract is None:
                contract = w3.eth.contract(address=address, abi=abi)
                endpoint.contracts[key] = contract
            return contract

    def health_summary(self) -> str:
        with self._lock:
            snapshot = [
                (e.url, e.successes, e.failures, max(0.0, e.cooldown_until - time.monotonic()))
                for e in self._endpoints
            ]
        return "; ".join(
            f"{redact_url(url)} success={successes} failures={failures} cooldown={cooldown:.1f}s"
            for url, successes, failures, cooldown in snapshot
        )


def setup_logging(level: str) -> None:
    numeric = getattr(logging, level.upper(), None)
    if not isinstance(numeric, int):
        raise ValueError(f"Invalid log level: {level}")
    logging.basicConfig(
        level=max(numeric, logging.WARNING),
        format="%(asctime)s | %(levelname)s | %(message)s",
    )
    LOG.setLevel(numeric)
    # Transport DEBUG logs may include authenticated URLs or HTTP paths.
    for name in ("web3", "urllib3", "requests", "httpx", "httpcore"):
        logging.getLogger(name).setLevel(max(numeric, logging.WARNING))


def to_checksum_address(value: str) -> str:
    method = getattr(Web3, "to_checksum_address", None) or getattr(Web3, "toChecksumAddress", None)
    if method is None:
        raise RuntimeError("Unsupported Web3.py version")
    return str(method(value))


def is_address(value: str) -> bool:
    method = getattr(Web3, "is_address", None) or getattr(Web3, "isAddress", None)
    if method is None:
        raise RuntimeError("Unsupported Web3.py version")
    return bool(method(value))


def validate_address(value: str, label: str) -> str:
    value = value.strip()
    if not is_address(value):
        raise ValueError(f"Invalid {label}: {value!r}")
    return to_checksum_address(value)


def redact_url(url: str) -> str:
    """Log RPC endpoint identity without credentials, API keys, or query strings."""
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return "<invalid RPC URL>"
        host = parsed.hostname
        if ":" in host:
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        suffix = "/…" if parsed.path not in {"", "/"} else "/"
        if parsed.query or parsed.fragment:
            suffix += "?…"
        return f"{parsed.scheme}://{host}{port}{suffix}"
    except ValueError:
        return "<invalid RPC URL>"


def compact_error(exc: BaseException | None) -> str:
    if exc is None:
        return "unknown error"
    text = " ".join(str(exc).split())
    # Exception messages from HTTP clients frequently include full authenticated URLs.
    text = HTTP_URL_PATTERN.sub(lambda match: redact_url(match.group(0)), text)
    return text[:500]


class ScanCancelled(RuntimeError):
    """The main thread requested that running workers stop."""


class RpcCallError(RuntimeError):
    """An RPC call failed after its retry policy was applied."""

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


class InvalidBalanceResponse(ValueError):
    """The RPC returned a malformed ERC-1155 balance."""


class InvalidBatchResponse(InvalidBalanceResponse):
    """The contract returned a malformed balanceOfBatch result."""


def checked_balance(value: Any) -> int:
    # Web3 ABI decoding should return integers, never numeric strings,
    # floats, booleans or negative numbers. Do not silently coerce them.
    if type(value) is not int or not 0 <= value <= MAX_UINT256:
        raise InvalidBalanceResponse("Invalid uint256 balance returned by RPC")
    return value


def is_retryable_rpc_error(exc: BaseException) -> bool:
    """Distinguish transient RPC failures from contract or oversized-call errors.

    In particular, a rate-limit response must not cause adaptive batch
    splitting: splitting it would amplify the provider's overload.
    """
    if isinstance(exc, RpcCallError):
        return exc.retryable
    if isinstance(exc, (InvalidBalanceResponse, ContractLogicError, BadFunctionCallOutput)):
        return False
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status == 429:
        return True
    if status == 413:
        return False
    # Classify using the entire message (the log rendering is truncated).
    text = HTTP_URL_PATTERN.sub("<rpc URL>", str(exc)).lower()
    # Rate limits can contain "limit exceeded", which otherwise looks like a
    # deterministic oversized batch. Prefer retry/failover for these errors.
    if any(marker in text for marker in (
        "rate limit", "rate-limit", "too many requests",
        "throttl", "quota exceeded", "request limit exceeded",
    )) or re.search(r"\b429\b", text):
        return True
    deterministic_markers = (
        "execution reverted",
        "invalid opcode",
        "out of gas",
        "gas required exceeds allowance",
        "response size exceeded",
        "request entity too large",
        "request too large",
        "content too large",
        "payload too large",
        "batch limit",
        "too many results",
        "query returned more than",
    )
    return not any(marker in text for marker in deterministic_markers)


class AdaptiveBatchSizer:
    """Learns a conservative working batch size after oversized/reverting calls."""

    def __init__(self, initial: int) -> None:
        self._limit = max(1, initial)
        self._lock = threading.Lock()

    def get(self) -> int:
        with self._lock:
            return self._limit

    def reduce_after_failure(self, failed_size: int) -> int:
        candidate = max(1, (failed_size + 1) // 2)
        with self._lock:
            if candidate < self._limit:
                old = self._limit
                self._limit = candidate
                LOG.warning("Adaptive batch limit reduced: %s -> %s", old, self._limit)
            return self._limit


def unique_preserving_order(values: Iterable[T]) -> list[T]:
    result: list[T] = []
    seen: set[T] = set()
    for value in values:
        if value not in seen:
            seen.add(value)
            result.append(value)
    return result


def iter_chunks(items: Sequence[int], size: int) -> Iterator[list[int]]:
    for start in range(0, len(items), size):
        yield list(items[start : start + size])


def normalize_token_ids(values: Iterable[int]) -> list[int]:
    seen: set[int] = set()
    for token_id in values:
        if type(token_id) is not int:
            raise ValueError(f"Token ID must be an integer: {token_id!r}")
        if token_id < 0:
            raise ValueError(f"Token ID cannot be negative: {token_id}")
        if token_id > MAX_UINT256:
            raise ValueError(f"Token ID exceeds uint256 range: {token_id}")
        seen.add(token_id)
    return sorted(seen)


def parse_integer(value: str) -> int:
    """Parse decimal (including leading zeros) or Python-prefixed integers."""
    return int(value, 10 if re.fullmatch(r"[+-]?[0-9]+", value) else 0)


def parse_token_file(path_value: str | None) -> list[int]:
    if not path_value:
        return []
    path = Path(path_value)
    if not path.is_file():
        raise FileNotFoundError(f"Token file not found: {path}")
    values: list[int] = []
    with path.open("r", encoding="utf-8-sig") as handle:
        for line_number, line in enumerate(handle, 1):
            clean = line.split("#", 1)[0].strip()
            if not clean:
                continue
            for part in clean.replace(",", " ").split():
                try:
                    values.append(parse_integer(part))
                except ValueError as exc:
                    raise ValueError(f"Invalid token ID at {path}:{line_number}: {part!r}") from exc
    return values


def load_abi(path_value: str | None) -> list[dict[str, Any]]:
    if not path_value:
        return MINIMAL_ERC1155_ABI
    path = Path(path_value)
    if not path.is_file():
        raise FileNotFoundError(f"ABI file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid ABI JSON: {path}: {exc}") from exc
    if isinstance(data, dict) and isinstance(data.get("abi"), list):
        data = data["abi"]
    if not isinstance(data, list):
        raise ValueError("ABI must be a JSON list or an object containing an 'abi' list")

    required = {
        "balanceOf": (["address", "uint256"], ["uint256"]),
        "balanceOfBatch": (["address[]", "uint256[]"], ["uint256[]"]),
    }
    for name, (inputs, outputs) in required.items():
        if not any(
            isinstance(item, dict)
            and item.get("type") == "function"
            and item.get("name") == name
            and isinstance(item.get("inputs"), list)
            and all(isinstance(arg, dict) for arg in item["inputs"])
            and [arg.get("type") for arg in item["inputs"]] == inputs
            and isinstance(item.get("outputs"), list)
            and all(isinstance(arg, dict) for arg in item["outputs"])
            and [arg.get("type") for arg in item["outputs"]] == outputs
            for item in data
        ):
            raise ValueError(f"ABI is missing the expected ERC-1155 signature for {name}")
    return data


def read_wallets(path_value: str, *, strict: bool) -> tuple[list[str], list[dict[str, Any]]]:
    path = Path(path_value)
    if not path.is_file():
        raise FileNotFoundError(f"Wallet file not found: {path}")

    wallets: list[str] = []
    errors: list[dict[str, Any]] = []
    seen: set[str] = set()

    with path.open("r", encoding="utf-8-sig") as handle:
        for line_number, line in enumerate(handle, 1):
            clean = line.split("#", 1)[0].strip()
            if not clean:
                continue
            fields = clean.replace(",", " ").split()
            raw = fields[0] if fields else clean
            try:
                wallet = validate_address(raw, "wallet address")
            except ValueError as exc:
                item = {"line": line_number, "value": raw, "error": str(exc)}
                errors.append(item)
                if strict:
                    raise ValueError(f"Invalid wallet at {path}:{line_number}: {raw!r}") from exc
                LOG.warning("Skipping invalid wallet at line %s: %s", line_number, raw)
                continue
            key = wallet.lower()
            if key not in seen:
                seen.add(key)
                wallets.append(wallet)

    return wallets, errors


def write_invalid_wallets(path_value: str | None, invalid_wallets: list[dict[str, Any]]) -> None:
    if not path_value:
        return
    path = Path(path_value)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for item in invalid_wallets:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
    LOG.info("Invalid-wallet report written: %s (%s rows)", path, len(invalid_wallets))


def token_set_hash(token_ids: Sequence[int]) -> str:
    payload = ",".join(str(token_id) for token_id in token_ids).encode("ascii")
    return hashlib.sha256(payload).hexdigest()


def scan_identity(contract: str, chain_id: int, token_hash: str) -> str:
    payload = f"{contract.lower()}|{chain_id}|{token_hash}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def repair_truncated_jsonl_tail(path: Path) -> bool:
    """Repair only a torn final JSONL record; never hide corruption in the middle."""
    if not path.exists() or path.stat().st_size == 0:
        return False

    with path.open("rb") as handle:
        handle.seek(-1, os.SEEK_END)
        if handle.read(1) == b"\n":
            return False

        size = handle.tell()
        # Scan backwards in blocks to avoid loading the full history into memory.
        cursor = size
        last_newline = -1
        while cursor > 0:
            start = max(0, cursor - 65536)
            handle.seek(start)
            chunk = handle.read(cursor - start)
            offset = chunk.rfind(b"\n")
            if offset >= 0:
                last_newline = start + offset
                break
            cursor = start

        handle.seek(last_newline + 1)
        tail = handle.read()

    try:
        decoded_tail = tail.decode("utf-8-sig" if last_newline < 0 else "utf-8")
        if decoded_tail.strip():
            json.loads(decoded_tail)
    except (UnicodeDecodeError, json.JSONDecodeError):
        # Always retain a copy of the specific damaged file. Reusing an old
        # .truncated backup would discard evidence from later interrupted runs.
        base_backup = path.with_suffix(path.suffix + ".truncated")
        suffix = 0
        while True:
            backup = base_backup if suffix == 0 else Path(f"{base_backup}.{suffix}")
            try:
                with backup.open("xb") as destination, path.open("rb") as original:
                    shutil.copyfileobj(original, destination)
                break
            except FileExistsError:
                suffix += 1
        with path.open("r+b") as handle:
            handle.truncate(last_newline + 1)
        LOG.warning(
            "Removed a truncated final JSONL record from %s; original saved as %s",
            path,
            backup,
        )
        return True

    # Valid final JSON value, merely missing its line terminator.
    with path.open("ab") as handle:
        handle.write(b"\n")
    return True


def load_resume_state(
    path: Path, *, token_ids: Sequence[int] | None = None,
    allow_truncated_tail: bool = False,
) -> ResumeState:
    if not path.exists() or path.stat().st_size == 0:
        return ResumeState(completed_wallets=set(), metadata=None)

    completed: set[str] = set()
    success_hashes: dict[str, str] = {}
    allowed_ids = set(token_ids) if token_ids is not None else None
    metadata: dict[str, Any] | None = None
    with path.open("rb") as handle:
        for line_number, raw_line in enumerate(handle, 1):
            try:
                line = raw_line.decode("utf-8-sig" if line_number == 1 else "utf-8")
                if not line.strip():
                    continue
                item = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                if allow_truncated_tail and not raw_line.endswith(b"\n"):
                    break
                raise ValueError(
                    f"Malformed JSONL at {path}:{line_number}; refusing unsafe resume"
                ) from exc

            if not isinstance(item, dict):
                raise ValueError(f"Unexpected JSONL value at {path}:{line_number}")

            if "_meta" in item:
                new_metadata = item["_meta"]
                if (
                    not isinstance(new_metadata, dict)
                    or type(new_metadata.get("token_count")) is not int
                    or new_metadata["token_count"] <= 0
                    or type(new_metadata.get("block")) is not int
                    or new_metadata["block"] < 0
                    or type(new_metadata.get("chain_id")) is not int
                    or new_metadata["chain_id"] < 0
                ):
                    raise ValueError(f"Invalid fixed-snapshot metadata at {path}:{line_number}")
                if metadata is None:
                    if completed:
                        raise ValueError(f"Scan metadata must precede wallet rows in {path}")
                    metadata = new_metadata
                elif new_metadata != metadata:
                    raise ValueError(f"Conflicting scan metadata at {path}:{line_number}")
                continue

            if metadata is None:
                raise ValueError(f"Wallet row precedes scan metadata at {path}:{line_number}")

            # A success must not be skipped if its record came from another block
            # or was partially/incorrectly assembled in a previous run.
            required = {
                "scan_id": metadata.get("scan_id"),
                "contract": metadata.get("contract"),
                "chain_id": metadata.get("chain_id"),
                "block": metadata.get("block"),
                "checked_token_count": metadata.get("token_count"),
            }
            if any(
                type(item.get(key)) is not type(value) or item.get(key) != value
                for key, value in required.items()
            ):
                raise ValueError(f"Wallet row metadata mismatch at {path}:{line_number}")

            wallet = item.get("wallet")
            if not isinstance(wallet, str) or not is_address(wallet):
                raise ValueError(f"Invalid wallet in JSONL at {path}:{line_number}")
            if not isinstance(item.get("ok"), bool):
                raise ValueError(f"Invalid wallet status in JSONL at {path}:{line_number}")
            if item["ok"]:
                # Never silently skip a wallet based on a syntactically valid
                # but incomplete or inconsistent success record.
                tokens = item.get("tokens")
                count = item.get("positive_balance_count")
                units = item.get("total_token_units")
                if (
                    not isinstance(tokens, list)
                    or type(count) is not int
                    or type(units) is not int
                    or count != len(tokens)
                    or units < 0
                ):
                    raise ValueError(f"Invalid successful wallet totals at {path}:{line_number}")
                total = 0
                seen_ids: set[int] = set()
                for token in tokens:
                    if not isinstance(token, dict):
                        raise ValueError(f"Invalid token entry at {path}:{line_number}")
                    token_id = token.get("token_id")
                    balance = token.get("balance")
                    if (
                        type(token_id) is not int
                        or not 0 <= token_id <= MAX_UINT256
                        or token_id in seen_ids
                        or (allowed_ids is not None and token_id not in allowed_ids)
                        or type(balance) is not int
                        or balance <= 0
                        or balance > MAX_UINT256
                    ):
                        raise ValueError(f"Invalid token balance at {path}:{line_number}")
                    seen_ids.add(token_id)
                    total += balance
                if total != units or count > metadata.get("token_count", -1):
                    raise ValueError(f"Inconsistent successful wallet totals at {path}:{line_number}")
                key = wallet.lower()
                # Redundant identical success rows are safe, but conflicting
                # balances for the same fixed snapshot must not be ignored.
                normalized = sorted((token["token_id"], token["balance"]) for token in tokens)
                fingerprint = hashlib.sha256(
                    json.dumps(normalized, separators=(",", ":")).encode("ascii")
                ).hexdigest()
                previous = success_hashes.setdefault(key, fingerprint)
                if previous != fingerprint:
                    raise ValueError(f"Conflicting successful wallet rows at {path}:{line_number}")
                completed.add(key)

    return ResumeState(completed_wallets=completed, metadata=metadata)


def validate_resume_metadata(
    metadata: dict[str, Any] | None,
    *,
    scan_id: str,
    contract: str,
    chain_id: int,
    token_hash: str,
    token_count: int,
) -> None:
    if metadata is None:
        raise ValueError(
            "--resume requires a v2 JSONL file containing scan metadata. "
            "The existing output looks legacy/metadata-less; use a new output file or --clear-output."
        )

    expected = {
        "schema": JSONL_SCHEMA,
        "scan_id": scan_id,
        "contract": contract,
        "chain_id": chain_id,
        "token_set_hash": token_hash,
        "token_count": token_count,
    }
    mismatches: list[str] = []
    for key, value in expected.items():
        actual = metadata.get(key)
        if key == "contract" and isinstance(actual, str):
            same = actual.lower() == str(value).lower()
        else:
            same = type(actual) is type(value) and actual == value
        if not same:
            mismatches.append(f"{key}: existing={actual!r}, requested={value!r}")
    block = metadata.get("block")
    if type(block) is not int or block < 0:
        mismatches.append(f"block: invalid fixed snapshot {block!r}")
    if mismatches:
        raise ValueError("Resume output belongs to another scan: " + "; ".join(mismatches))


class ResultWriter:
    def __init__(
        self,
        path_value: str,
        output_format: str,
        *,
        flush: bool,
        metadata: dict[str, Any] | None,
        write_metadata: bool,
    ) -> None:
        self.path = Path(path_value)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.format = output_format
        self.flush = flush
        self.handle = self.path.open("a", encoding="utf-8", buffering=1 if flush else -1)

        if output_format == "jsonl" and metadata is not None and write_metadata:
            self.handle.write(
                json.dumps({"_meta": metadata}, ensure_ascii=False, separators=(",", ":")) + "\n"
            )

    def close(self) -> None:
        if not self.handle.closed:
            self.handle.close()

    def __enter__(self) -> "ResultWriter":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def write(self, result: dict[str, Any]) -> None:
        if self.format == "jsonl":
            self.handle.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
        else:
            wallet = result["wallet"]
            self.handle.write(f"Address: {wallet}\n")
            if not result.get("ok"):
                self.handle.write(f"  ERROR: {result.get('error', 'unknown error')}\n\n")
            else:
                tokens = result.get("tokens", [])
                if tokens:
                    for token in tokens:
                        self.handle.write(
                            f"  Token ID: {token['token_id']}, Balance: {token['balance']}\n"
                        )
                else:
                    self.handle.write("  No ERC1155 tokens found.\n")
                self.handle.write("\n")

        if self.flush:
            self.handle.flush()


def ensure_contract(pool: RpcPool, address: str, block_identifier: int | str = "latest") -> None:
    # Check the same block used for balance calls. A contract may exist at
    # latest but not at an older explicitly requested block.
    code = pool.call(
        lambda w3: w3.eth.get_code(address, block_identifier=block_identifier),
        f"eth_getCode block={block_identifier}",
        retryable=is_retryable_rpc_error,
    )
    if not code or len(bytes(code)) == 0:
        raise ValueError(f"No contract bytecode at {address} at block {block_identifier}")


def fetch_batch(
    pool: RpcPool,
    contract_address: str,
    abi: list[dict[str, Any]],
    wallet: str,
    token_ids: Sequence[int],
    block_identifier: int | str,
) -> list[int]:
    addresses = [wallet] * len(token_ids)

    def invoke(w3: Web3) -> list[int]:
        contract = pool.get_contract(w3, contract_address, abi)
        values = contract.functions.balanceOfBatch(addresses, list(token_ids)).call(
            block_identifier=block_identifier
        )
        if not isinstance(values, (list, tuple)) or len(values) != len(token_ids):
            raise InvalidBatchResponse(
                f"balanceOfBatch returned an invalid response for {len(token_ids)} IDs"
            )
        return [checked_balance(value) for value in values]

    return pool.call(
        invoke,
        f"balanceOfBatch wallet={wallet} ids={len(token_ids)}",
        retryable=is_retryable_rpc_error,
    )


def fetch_single(
    pool: RpcPool,
    contract_address: str,
    abi: list[dict[str, Any]],
    wallet: str,
    token_id: int,
    block_identifier: int | str,
) -> int:
    def invoke(w3: Web3) -> int:
        contract = pool.get_contract(w3, contract_address, abi)
        return checked_balance(
            contract.functions.balanceOf(wallet, token_id).call(
                block_identifier=block_identifier
            )
        )

    return pool.call(
        invoke,
        f"balanceOf wallet={wallet} token={token_id}",
        retryable=is_retryable_rpc_error,
    )


def fetch_chunk_adaptive(
    pool: RpcPool,
    contract_address: str,
    abi: list[dict[str, Any]],
    wallet: str,
    token_ids: Sequence[int],
    block_identifier: int | str,
    *,
    allow_batch: bool,
    batch_sizer: AdaptiveBatchSizer,
) -> list[tuple[int, int]]:
    if not token_ids:
        return []

    if allow_batch and len(token_ids) > 1:
        try:
            balances = fetch_batch(
                pool, contract_address, abi, wallet, token_ids, block_identifier
            )
            return [
                (token_id, balance)
                for token_id, balance in zip(token_ids, balances)
                if balance > 0
            ]
        except RpcCallError as exc:
            if exc.retryable:
                # Transport/rate-limit failures are not cured by recursively
                # multiplying the number of eth_call requests.
                raise

            batch_sizer.reduce_after_failure(len(token_ids))
            midpoint = len(token_ids) // 2
            LOG.warning(
                "Batch of %s IDs failed with a deterministic/size error; splitting into %s + %s: %s",
                len(token_ids),
                midpoint,
                len(token_ids) - midpoint,
                compact_error(exc.__cause__ or exc),
            )
            left = fetch_chunk_adaptive(
                pool,
                contract_address,
                abi,
                wallet,
                token_ids[:midpoint],
                block_identifier,
                allow_batch=True,
                batch_sizer=batch_sizer,
            )
            right = fetch_chunk_adaptive(
                pool,
                contract_address,
                abi,
                wallet,
                token_ids[midpoint:],
                block_identifier,
                allow_batch=True,
                batch_sizer=batch_sizer,
            )
            return left + right

    found = []
    for token_id in token_ids:
        balance = fetch_single(
            pool, contract_address, abi, wallet, token_id, block_identifier
        )
        if balance > 0:
            found.append((token_id, balance))
    return found


def scan_wallet(
    pool: RpcPool,
    contract_address: str,
    abi: list[dict[str, Any]],
    wallet: str,
    token_ids: Sequence[int],
    block_identifier: int | str,
    *,
    chunk_size: int,
    no_batch: bool,
    batch_sizer: AdaptiveBatchSizer,
) -> list[tuple[int, int]]:
    found: list[tuple[int, int]] = []
    if chunk_size <= 0:
        raise ValueError("chunk_size must be greater than zero")
    position = 0
    while position < len(token_ids):
        effective_size = 1 if no_batch else min(chunk_size, batch_sizer.get())
        chunk = token_ids[position : position + effective_size]
        found.extend(
            fetch_chunk_adaptive(
                pool,
                contract_address,
                abi,
                wallet,
                chunk,
                block_identifier,
                allow_batch=not no_batch,
                batch_sizer=batch_sizer,
            )
        )
        position += len(chunk)
    return sorted(found)


def resolve_rpc_urls(cli_urls: Sequence[str] | None) -> list[str]:
    values: list[str] = []
    if cli_urls:
        values.extend(url.strip() for url in cli_urls if url.strip())
    env_value = os.getenv("POLYGON_RPC_URLS") or os.getenv("POLYGON_RPC_URL")
    if env_value:
        values.extend(part.strip() for part in env_value.split(",") if part.strip())
    if not values:
        values.append(DEFAULT_RPC)
    return unique_preserving_order(values)


def resolve_block(
    args: argparse.Namespace,
    pool: RpcPool,
    resume_metadata: dict[str, Any] | None,
) -> int | str:
    if args.block == "latest":
        if args.resume:
            raise ValueError(
                "--resume cannot be combined with --block latest because resumed rows would not share one snapshot"
            )
        return "latest"

    if args.block == "snapshot":
        if args.resume and resume_metadata is not None:
            existing_block = resume_metadata.get("block")
            if type(existing_block) is not int or existing_block < 0:
                raise ValueError("Resume metadata does not contain a valid fixed snapshot block")
            LOG.info("Reusing snapshot block from output: %s", existing_block)
            return existing_block
        return pool.call(lambda w3: int(w3.eth.block_number), "get snapshot block")

    try:
        block = parse_integer(args.block)
    except ValueError as exc:
        raise ValueError("--block must be 'snapshot', 'latest', or an integer") from exc
    if block < 0:
        raise ValueError("--block cannot be negative")

    if args.resume and resume_metadata is not None:
        existing_block = resume_metadata.get("block")
        if existing_block != block:
            raise ValueError(
                f"Resume output uses block {existing_block}, but --block requested {block}"
            )
    return block


def bounded_executor_map(
    executor: ThreadPoolExecutor,
    fn: Callable[[T], Any],
    items: Iterable[T],
    *,
    max_pending: int,
) -> Iterator[Any]:
    """Map with bounded submission while preserving input/result order.

    Futures are consumed in submission order. Workers still execute concurrently,
    but completion timing can no longer reorder wallet rows in the output file.
    """
    if max_pending <= 0:
        raise ValueError("max_pending must be greater than zero")

    iterator = iter(items)
    pending: deque[Future[Any]] = deque()

    def fill() -> None:
        while len(pending) < max_pending:
            try:
                item = next(iterator)
            except StopIteration:
                return
            pending.append(executor.submit(fn, item))

    fill()
    while pending:
        # result() waits only for the oldest submitted task; later tasks continue
        # running in parallel while preserving deterministic output ordering.
        future = pending.popleft()
        yield future.result()
        fill()


def paths_collide(first: Path, second: Path) -> bool:
    if first.resolve() == second.resolve():
        return True
    try:
        return first.samefile(second)
    except FileNotFoundError:
        return False


def validate_output_path(path: Path) -> None:
    if path.exists() and not path.is_file():
        raise ValueError(f"Output destination is not a regular file: {path}")
    if path.is_symlink() and not path.exists():
        raise ValueError(f"Output destination is a dangling symlink: {path}")


def process(args: argparse.Namespace) -> int:
    if args.resume and args.clear_output:
        raise ValueError("--resume and --clear-output cannot be used together")
    if args.resume and args.format != "jsonl":
        raise ValueError("--resume is supported only with --format jsonl")
    if args.resume and args.block == "latest":
        raise ValueError("--resume cannot be combined with --block latest")
    if args.chunk_size <= 0:
        raise ValueError("--chunk-size must be greater than zero")
    if args.retries <= 0:
        raise ValueError("--retries must be greater than zero")
    if not math.isfinite(args.retry_sleep) or args.retry_sleep < 0:
        raise ValueError("--retry-sleep must be finite and nonnegative")
    if args.request_timeout <= 0:
        raise ValueError("--request-timeout must be greater than zero")
    if not math.isfinite(args.rpc_cooldown) or args.rpc_cooldown < 0:
        raise ValueError("--rpc-cooldown must be finite and nonnegative")
    if args.workers <= 0:
        raise ValueError("--workers must be greater than zero")
    if args.chain_id < -1:
        raise ValueError("--chain-id must be -1 or a nonnegative integer")

    contract_address = validate_address(args.contract, "contract address")
    token_ids = normalize_token_ids((args.tokens or []) + parse_token_file(args.token_file))
    if not token_ids:
        raise ValueError("Provide token IDs through --tokens and/or --token-file")

    abi = load_abi(args.abi)
    wallets, invalid_wallets = read_wallets(args.wallets, strict=args.strict_wallets)
    output_path = Path(args.output)
    validate_output_path(output_path)
    input_paths = [Path(args.wallets)]
    if args.token_file:
        input_paths.append(Path(args.token_file))
    if args.abi:
        input_paths.append(Path(args.abi))
    if any(paths_collide(output_path, source) for source in input_paths):
        raise ValueError("--output must not overwrite a wallet, token, or ABI input file")
    if args.invalid_wallets_output:
        report_path = Path(args.invalid_wallets_output)
        validate_output_path(report_path)
        if paths_collide(report_path, output_path) or any(
            paths_collide(report_path, source) for source in input_paths
        ):
            raise ValueError("--invalid-wallets-output must be distinct from input and output files")
    # Validate mode and destination before writing auxiliary output.
    if (
        args.format == "jsonl"
        and output_path.exists()
        and output_path.stat().st_size > 0
        and not args.resume
        and not args.clear_output
    ):
        raise ValueError(
            f"Output already exists and is not empty: {output_path}. "
            "Use --resume for the same scan, --clear-output to replace it, or choose another --output. "
            "This prevents accidental mixing of unrelated scans."
        )

    write_invalid_wallets(args.invalid_wallets_output, invalid_wallets)
    if not wallets:
        raise ValueError("No valid wallet addresses found")

    if args.resume:
        resume_state = load_resume_state(
            output_path, token_ids=token_ids, allow_truncated_tail=True
        )
    else:
        resume_state = ResumeState(set(), None)

    pool = RpcPool(
        resolve_rpc_urls(args.rpc),
        timeout=args.request_timeout,
        expected_chain_id=None if args.chain_id < 0 else args.chain_id,
        retries=args.retries,
        retry_sleep=args.retry_sleep,
        cooldown_base=args.rpc_cooldown,
    )
    effective_chain_id = pool.chain_id
    t_hash = token_set_hash(token_ids)
    scan_id = scan_identity(contract_address, effective_chain_id, t_hash)

    if args.resume and resume_state.metadata is not None:
        validate_resume_metadata(
            resume_state.metadata,
            scan_id=scan_id,
            contract=contract_address,
            chain_id=effective_chain_id,
            token_hash=t_hash,
            token_count=len(token_ids),
        )

    block_identifier = resolve_block(args, pool, resume_state.metadata)
    ensure_contract(pool, contract_address, block_identifier)

    # Do not mutate a resume file until its identity and snapshot have passed
    # validation; otherwise even a mismatched invocation could truncate it.
    if args.resume:
        repair_truncated_jsonl_tail(output_path)

    metadata = {
        "schema": JSONL_SCHEMA,
        "scan_id": scan_id,
        "contract": contract_address,
        "chain_id": effective_chain_id,
        "token_set_hash": t_hash,
        "token_count": len(token_ids),
        "block": block_identifier,
        "created_at": int(time.time()),
    }

    if resume_state.metadata is not None:
        # Keep the exact stored contract spelling in newly appended rows.
        metadata = resume_state.metadata

    completed = resume_state.completed_wallets if args.resume else set()
    wallets_to_scan = [wallet for wallet in wallets if wallet.lower() not in completed]
    skipped_resume = len(wallets) - len(wallets_to_scan)

    LOG.info(
        "Scan start | wallets=%s pending=%s tokens=%s chunk=%s workers=%s block=%s invalid_wallets=%s scan_id=%s",
        len(wallets),
        len(wallets_to_scan),
        len(token_ids),
        args.chunk_size,
        args.workers,
        block_identifier,
        len(invalid_wallets),
        scan_id[:12],
    )

    started = time.monotonic()
    successful = 0
    failed = 0
    wallets_with_tokens = 0
    positive_token_ids = 0
    total_token_units = 0
    batch_sizer = AdaptiveBatchSizer(args.chunk_size)

    def scan_one(wallet: str) -> dict[str, Any]:
        wallet_started = time.monotonic()
        try:
            tokens = scan_wallet(
                pool,
                contract_address,
                abi,
                wallet,
                token_ids,
                block_identifier,
                chunk_size=args.chunk_size,
                no_batch=args.no_batch,
                batch_sizer=batch_sizer,
            )
            units = sum(balance for _, balance in tokens)
            return {
                "wallet": wallet,
                "ok": True,
                "scan_id": scan_id,
                "contract": metadata["contract"],
                "chain_id": effective_chain_id,
                "block": block_identifier,
                "checked_token_count": len(token_ids),
                "positive_balance_count": len(tokens),
                "total_token_units": units,
                "tokens": [
                    {"token_id": token_id, "balance": balance}
                    for token_id, balance in tokens
                ],
                "elapsed_ms": round((time.monotonic() - wallet_started) * 1000),
                "timestamp": int(time.time()),
            }
        except ScanCancelled:
            raise
        except Exception as exc:
            LOG.error("Wallet failed: %s | %s", wallet, compact_error(exc))
            return {
                "wallet": wallet,
                "ok": False,
                "scan_id": scan_id,
                "contract": metadata["contract"],
                "chain_id": effective_chain_id,
                "block": block_identifier,
                "checked_token_count": len(token_ids),
                "positive_balance_count": 0,
                "total_token_units": 0,
                "tokens": [],
                "error": compact_error(exc),
                "elapsed_ms": round((time.monotonic() - wallet_started) * 1000),
                "timestamp": int(time.time()),
            }

    # Avoid deleting existing output until RPC, identity, block and contract
    # checks have all succeeded. --clear-output remains an explicit replace.
    if args.clear_output:
        output_path.unlink(missing_ok=True)
    write_metadata = args.format == "jsonl" and (
        args.resume and resume_state.metadata is None
        or not output_path.exists()
        or output_path.stat().st_size == 0
    )
    with ResultWriter(
        args.output,
        args.format,
        flush=not args.no_flush,
        metadata=metadata,
        write_metadata=write_metadata,
    ) as writer:
        if args.workers == 1:
            result_iter = map(scan_one, wallets_to_scan)
            executor = None
        else:
            executor = ThreadPoolExecutor(max_workers=args.workers, thread_name_prefix="wallet-scan")
            result_iter = bounded_executor_map(
                executor,
                scan_one,
                wallets_to_scan,
                max_pending=args.workers * 2,
            )

        try:
            for index, result in enumerate(result_iter, 1):
                writer.write(result)

                if result["ok"]:
                    successful += 1
                    if result["positive_balance_count"] > 0:
                        wallets_with_tokens += 1
                        positive_token_ids += int(result["positive_balance_count"])
                        total_token_units += int(result["total_token_units"])
                else:
                    failed += 1
                    if args.fail_fast:
                        raise RuntimeError(
                            f"Wallet failed: {result['wallet']}: {result.get('error', 'unknown error')}"
                        )

                LOG.info(
                    "Progress %s/%s | %s | positive_ids=%s units=%s | %sms | batch_limit=%s",
                    index,
                    len(wallets_to_scan),
                    result["wallet"],
                    result.get("positive_balance_count", 0),
                    result.get("total_token_units", 0),
                    result.get("elapsed_ms", 0),
                    batch_sizer.get(),
                )
        except BaseException:
            # Running threads cannot be forcibly terminated; stop subsequent
            # calls and interrupt backoff/cooldown waits before joining them.
            pool.cancel()
            raise
        finally:
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)

    LOG.info(
        "Completed | success=%s failed=%s skipped_resume=%s wallets_with_tokens=%s "
        "positive_token_ids=%s total_token_units=%s elapsed=%.2fs",
        successful,
        failed,
        skipped_resume,
        wallets_with_tokens,
        positive_token_ids,
        total_token_units,
        time.monotonic() - started,
    )
    LOG.info("RPC health | %s", pool.health_summary())
    return 1 if failed else 0


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Check ERC-1155 balances for many wallets and token IDs."
    )
    parser.add_argument("--contract", required=True, help="ERC-1155 contract address")
    parser.add_argument(
        "--tokens", type=parse_integer, nargs="*",
        help="Token IDs (decimal or prefixed hexadecimal)",
    )
    parser.add_argument("--token-file", help="Text file containing token IDs")
    parser.add_argument("--wallets", default="wallet_addresses.txt", help="Wallet file")
    parser.add_argument("--output", default="wallet_tokens.jsonl", help="Output path")
    parser.add_argument(
        "--invalid-wallets-output",
        help="Optional JSONL file for invalid wallet rows",
    )
    parser.add_argument(
        "--abi",
        help="Optional ABI JSON. The built-in minimal ERC-1155 ABI is used by default",
    )
    parser.add_argument(
        "--rpc",
        action="append",
        help="RPC URL; repeat for failover. Env: POLYGON_RPC_URLS or POLYGON_RPC_URL",
    )
    parser.add_argument(
        "--chain-id",
        type=int,
        default=os.getenv("CHAIN_ID", str(DEFAULT_CHAIN_ID)),
        help="Expected chain ID; use -1 to auto-detect (RPC endpoints must still agree)",
    )
    parser.add_argument(
        "--block",
        default="snapshot",
        help="snapshot (default), latest, or an integer block number",
    )
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=os.getenv("CHUNK_SIZE", str(DEFAULT_CHUNK_SIZE)),
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=os.getenv("WORKERS", str(DEFAULT_WORKERS)),
        help="Wallets scanned concurrently (default: %(default)s)",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=os.getenv("RETRIES", str(DEFAULT_RETRIES)),
    )
    parser.add_argument(
        "--retry-sleep",
        type=float,
        default=os.getenv("RETRY_SLEEP", str(DEFAULT_RETRY_SLEEP)),
    )
    parser.add_argument(
        "--rpc-cooldown",
        type=float,
        default=os.getenv("RPC_COOLDOWN", str(DEFAULT_RPC_COOLDOWN)),
        help="Base cooldown in seconds for a failing RPC endpoint",
    )
    parser.add_argument(
        "--request-timeout",
        type=int,
        default=os.getenv("REQUEST_TIMEOUT", str(DEFAULT_TIMEOUT)),
    )
    parser.add_argument("--format", choices=("jsonl", "text"), default="jsonl")
    parser.add_argument("--no-batch", action="store_true", help="Use balanceOf only")
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Resume a matching v2 JSONL scan and reuse its fixed snapshot block",
    )
    parser.add_argument("--clear-output", action="store_true", help="Delete output before scan")
    parser.add_argument("--strict-wallets", action="store_true", help="Fail on first invalid wallet")
    parser.add_argument("--fail-fast", action="store_true", help="Stop after first wallet failure")
    parser.add_argument("--no-flush", action="store_true", help="Do not flush output after every wallet")
    parser.add_argument("--log-level", default=os.getenv("LOG_LEVEL", "INFO"))
    return parser.parse_args()


def main() -> int:
    try:
        load_dotenv()
        args = parse_args()
        setup_logging(args.log_level)
        return process(args)
    except KeyboardInterrupt:
        LOG.warning("Interrupted by user")
        return 130
    except Exception as exc:
        if logging.getLogger().handlers:
            # A raw traceback can expose authenticated RPC URLs in exception
            # messages, including chained HTTP errors.
            LOG.error("Fatal error: %s", compact_error(exc))
        else:
            print(f"Fatal error: {compact_error(exc)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
