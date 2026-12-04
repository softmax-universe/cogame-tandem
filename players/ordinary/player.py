"""Tandem decisions through the game's ordinary player WebSocket."""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import websocket
from capture import Capture
from checkpoint_client import CheckpointClient
from policy import default_order, prompt_for
from prompts import PromptSelection
from startup import ready_before_game


def parse_order_response(text: str) -> dict:
    """Parse a single JSON object, optionally inside one markdown code fence."""
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if len(lines) < 3 or lines[-1].strip() != "```":
            raise ValueError("Tandem response has an invalid code fence")
        inner = "\n".join(lines[1:-1]).strip()
        if "```" in inner:
            raise ValueError("Tandem response contains multiple code fences")
        stripped = inner
    try:
        action = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Tandem response is not a single JSON object: {exc.msg}") from None
    if not isinstance(action, dict):
        raise TypeError("Tandem response must be a JSON object")
    return action


def llm_mode_enabled() -> bool:
    return (
        os.environ.get("COWORLD_LLM_ENABLED", "").strip().lower() == "true"
        or bool(os.environ.get("COWORLD_LLM_ENDPOINT", "").strip())
    )


def choose(
    turn: dict,
    generator,
    strategy: str,
    evidence: dict | None = None,
    stage=None,
    checkpoint: CheckpointClient | None = None,
) -> tuple[dict, str, str, str]:
    view = turn["view"]
    selection = PromptSelection.from_config(turn["prompt_configuration"])
    system, user = prompt_for(view, strategy, selection)
    if generator and checkpoint:
        raise ValueError("Checkpoint HTTP and legacy adapter modes cannot be combined")
    if generator:
        completion = generator(
            [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ]
        )
        action = parse_order_response(completion)
        return action, "trained", system, user
    if strategy or checkpoint or llm_mode_enabled():
        endpoint = (
            checkpoint.endpoint
            if checkpoint
            else os.environ.get("COWORLD_LLM_ENDPOINT", "").rstrip("/")
        )
        if not endpoint and not os.environ.get("ANTHROPIC_API_KEY"):
            raise ValueError(
                "COWORLD_LLM_ENDPOINT or ANTHROPIC_API_KEY is required for model play"
            )
        model = (
            os.environ.get("COWORLD_LLM_MODEL", "anthropic/claude-haiku-5.5")
            if endpoint
            else os.environ.get("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")
        )
        if checkpoint:
            model = checkpoint.identity["model"]
        thinking = os.environ.get("COWORLD_LLM_THINKING")
        if thinking is not None and thinking != "disabled":
            raise ValueError("COWORLD_LLM_THINKING must be omitted or disabled")
        if thinking is not None and checkpoint:
            raise ValueError("Provider thinking controls cannot override a checkpoint")
        request_body = {
            "model": model,
            "max_tokens": 500,
            "system": system,
            "messages": [{"role": "user", "content": user}],
        }
        decoder = {"max_tokens": 500}
        if thinking is not None or (not checkpoint and model == "anthropic/claude-haiku-5.5"):
            request_body["thinking"] = {"type": "disabled"}
            decoder["thinking"] = {"type": "disabled"}
        body = json.dumps(request_body).encode()
        payload = json.loads(body)
        if evidence is not None:
            evidence.update(
                origin="model",
                model=model,
                request=payload,
                prompt=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                decoder=decoder,
            )
            if stage:
                stage("attempt_started", evidence)
        request = urllib.request.Request(
            (
                f"{endpoint}/v1/messages"
                if endpoint
                else "https://api.anthropic.com/v1/messages"
            ),
            body,
            {
                "Content-Type": "application/json",
                "anthropic-version": "2023-06-01",
                **({"Authorization": f"Bearer {checkpoint.key}"} if checkpoint else {}),
                **(
                    {"X-Coworld-Player-Slot": str(turn["seat"])}
                    if endpoint and "seat" in turn
                    else {}
                ),
                **({} if endpoint else {"x-api-key": os.environ["ANTHROPIC_API_KEY"]}),
            },
            method="POST",
        )
        started = time.monotonic()
        try:
            response = (
                checkpoint.open(request, timeout=6)
                if checkpoint
                else urllib.request.urlopen(request, timeout=6)
            )
        except urllib.error.HTTPError as error:
            response = error
        with response:
            raw = response.read().decode("utf-8")
            headers = dict(response.headers.items())
            status = response.status
            if status is None:
                raise ValueError("provider response has no HTTP status")
        if evidence is not None:
            lower = {name.lower(): value for name, value in headers.items()}
            evidence.update(
                raw_response=raw,
                response_headers=headers,
                provider_request_id=lower.get("request-id", lower.get("x-request-id")),
                platform_call_id=lower.get("x-softmax-llm-call-id"),
                latency_ms=(time.monotonic() - started) * 1000,
                model_identity=lower.get("x-coworld-checkpoint-sha256"),
                tokenizer_identity=lower.get("x-coworld-tokenizer-sha256"),
                chat_template_sha256=lower.get("x-coworld-chat-template-sha256"),
            )
            if stage:
                stage("attempt_response", evidence)
        if not 200 <= status < 300:
            raise ValueError(f"provider HTTP {status}")
        if checkpoint:
            checkpoint.validate_headers(headers)
        payload = json.loads(raw)
        if checkpoint and payload.get("model") != checkpoint.identity["model"]:
            raise ValueError(
                "Checkpoint response model differs from the configured attestation"
            )
        text = "".join(
            block.get("text", "")
            for block in payload["content"]
            if block.get("type", "text") == "text"
        )
        if evidence is not None:
            evidence.update(
                response=text,
                model=payload.get("model", model),
                stop_reason=payload.get("stop_reason"),
                input_tokens=payload.get("usage", {}).get("input_tokens"),
                output_tokens=payload.get("usage", {}).get("output_tokens"),
            )
            sampling = payload.get("sampling_evidence")
            if sampling:
                evidence.update(
                    prompt_token_ids=sampling["prompt_token_ids"],
                    sampled_token_ids=sampling["completion_token_ids"],
                    behavior_logprobs=sampling.get("behavior_log_probs"),
                )
        action = parse_order_response(text)
        return action, "llm", system, user
    return default_order(view), "heuristic", system, user


def main() -> None:
    url = os.environ["COWORLD_PLAYER_WS_URL"]
    slot = int(parse_qs(urlsplit(url).query)["slot"][0])
    if "PLAYER_SCRIPTED" in os.environ:
        if llm_mode_enabled() or any(
            os.environ.get(name)
            for name in (
                "PLAYER_PROMPT",
                "TANDEM_ADAPTER_DIR",
                "TANDEM_CHECKPOINT_ENDPOINT",
                "TANDEM_CHECKPOINT_API_KEY",
                "TANDEM_CHECKPOINT_ATTESTATION",
            )
        ):
            raise ValueError("Scripted transport cannot use a model or checkpoint")
        scripted = os.environ["PLAYER_SCRIPTED"].strip().lower()
        if scripted not in {"porter", "mule"}:
            scripted = "porter"
        registration = json.dumps(
            {
                "type": "register",
                "scripted": scripted,
                "policy": os.environ.get("PLAYER_POLICY_LABEL", "").strip()[:48]
                or scripted,
            }
        ).encode()
        packet = bytes([0x81]) + len(registration).to_bytes(2, "little") + registration
        with ready_before_game():
            play_scripted(url, packet)
        return
    checkpoint = CheckpointClient.from_environment()
    adapter = os.environ.get("TANDEM_ADAPTER_DIR")
    generator = None
    if adapter:
        from posttrain import TransformersGenerator

        generator = TransformersGenerator(Path(adapter))
    strategy = os.environ.get("PLAYER_PROMPT", "")
    backend = (
        "checkpoint"
        if checkpoint
        else "trained"
        if adapter
        else "llm"
        if (strategy or llm_mode_enabled())
        else "heuristic"
    )
    capture_enabled = any(
        os.environ.get(key) == "1" for key in ("TANDEM_CAPTURE_TRAINING", "TANDEM_CAPTURE_RECEIPTS")
    )
    artifact = Capture(slot, backend) if capture_enabled else None
    registration = json.dumps(
        {
            "type": "register",
            "scripted": None,
            "policy": os.environ.get("PLAYER_POLICY_LABEL", backend)[:128],
        }
    ).encode()
    packet = bytes([0x81]) + len(registration).to_bytes(2, "little") + registration
    with ready_before_game():
        play(url, slot, packet, checkpoint, generator, strategy, artifact, backend)


def connect_player(url):
    deadline = time.monotonic() + 90
    while True:
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Tandem connection exceeded its 90-second limit")
            socket = websocket.create_connection(url, timeout=min(10, remaining))
            break
        except (OSError, websocket.WebSocketTimeoutException):
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)
    socket.settimeout(120)
    return socket


def play_scripted(url, packet):
    """Register the native server-side baseline; never compute an order here."""
    socket = connect_player(url)
    try:
        socket.send(packet, opcode=websocket.ABNF.OPCODE_BINARY)
        re_registered = False
        while True:
            try:
                opcode, _ = socket.recv_data(control_frame=True)
            except (OSError, websocket.WebSocketException):
                break
            if opcode == websocket.ABNF.OPCODE_CLOSE:
                break
            if not re_registered:
                socket.send(packet, opcode=websocket.ABNF.OPCODE_BINARY)
                re_registered = True
            socket.send(bytes([0x85]), opcode=websocket.ABNF.OPCODE_BINARY)
    finally:
        socket.close()
    print("ordinary scripted transport finished")


def play(url, slot, packet, checkpoint, generator, strategy, artifact, backend):
    socket = connect_player(url)
    socket.send(packet, opcode=websocket.ABNF.OPCODE_BINARY)
    re_registered = False
    pending = {}
    while True:
        opcode, data = socket.recv_data(control_frame=True)
        if opcode == websocket.ABNF.OPCODE_CLOSE:
            raise RuntimeError("Tandem closed before the final frame")
        if opcode == websocket.ABNF.OPCODE_BINARY:
            if not re_registered:
                socket.send(packet, opcode=websocket.ABNF.OPCODE_BINARY)
                re_registered = True
            socket.send(bytes([0x85]), opcode=websocket.ABNF.OPCODE_BINARY)
            continue
        if opcode != websocket.ABNF.OPCODE_TEXT:
            continue
        frame = json.loads(data)
        kind = frame["type"]
        if kind == "turn":
            evidence = {
                key: None
                for key in (
                    "model",
                    "prompt",
                    "request",
                    "response",
                    "raw_response",
                    "response_headers",
                    "provider_request_id",
                    "decoder",
                    "platform_call_id",
                    "rejection_reason",
                    "model_identity",
                    "tokenizer_identity",
                    "chat_template_sha256",
                    "stop_reason",
                    "latency_ms",
                    "input_tokens",
                    "output_tokens",
                    "prompt_token_ids",
                    "sampled_token_ids",
                    "behavior_logprobs",
                )
            }
            evidence.update(
                attempt_id=frame["attempt_id"], policy=backend, origin="unknown"
            )

            def stage(kind: str, retained: dict, issued: dict = frame) -> None:
                socket.send(
                    json.dumps(
                        {
                            "type": kind,
                            "turn": issued["turn"],
                            "attempt_id": issued["attempt_id"],
                            "training_attempt": retained,
                        }
                    )
                )

            try:
                action, source, system, user = choose(
                    frame, generator, strategy, evidence, stage, checkpoint
                )
            except (OSError, ValueError, KeyError, TypeError) as error:
                # Send an explicit rejected attempt so the game can retry inside its deadline.
                action, source = {}, "fallback"
                system, user = prompt_for(
                    frame["view"],
                    strategy,
                    PromptSelection.from_config(frame["prompt_configuration"]),
                )
                evidence["rejection_reason"] = f"{type(error).__name__}: {error}"[:400]
            attempts = pending.setdefault(frame["turn"], {})
            attempt_id = frame["attempt_id"]
            if attempt_id in attempts:
                raise ValueError("Duplicate Tandem attempt ID")
            identity = artifact.attempt(evidence, action, source) if artifact else None
            training = None
            if artifact and artifact.training:
                selection = PromptSelection.from_config(frame["prompt_configuration"])
                training = (system, user, action, source, frame["turn"], selection)
            attempts[attempt_id] = (identity, training)
            socket.send(
                json.dumps(
                    {
                        "type": "decision",
                        "turn": frame["turn"],
                        "attempt_id": frame["attempt_id"],
                        "action": action,
                        "source": source,
                        "training_attempt": evidence,
                    }
                )
            )
        elif kind == "decision_result":
            attempts = pending.pop(frame["turn"], {})
            accepted = frame["accepted"]
            selected = frame.get("selected_attempt_id")
            if type(accepted) is not bool or (
                "selected_attempt_id" in frame and accepted != (selected is not None)
            ):
                raise ValueError("Inconsistent Tandem decision result")
            if (selected is not None and selected not in attempts) or (accepted and not attempts):
                raise ValueError("Tandem acknowledged an unknown attempt")
            if artifact:
                artifact.record_result(frame, attempts)
        elif kind == "final":
            if pending:
                raise RuntimeError("Tandem ended with unacknowledged decisions")
            if artifact:
                artifact.upload(frame)
            break
    socket.close()
    print(f"Tandem ordinary player finished: slot={slot} backend={backend}", flush=True)


if __name__ == "__main__":
    main()
