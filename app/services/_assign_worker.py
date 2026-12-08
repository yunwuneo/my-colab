"""Subprocess entry point for Colab assignment, short exec, and guarded SSH."""
import contextlib
import json
import os
import sys
from uuid import UUID

from colab_cli.client import Accelerator, Variant, resolve_assign_shape
from colab_cli.runtime import ColabRuntime
from colab_cli.state import SessionState, StateStore

from app.core.config import HIGH_MEM_SUPPORTED
from app.services.colab_adapter import ColabError, classify, open_client


def assign(request):
    os.environ["COLAB_CLI_ASSIGN_RETRIES"] = "0"
    os.environ["COLAB_CLI_REQUEST_TIMEOUT"] = "45"
    client = open_client(os.environ["GOOGLE_APPLICATION_CREDENTIALS"], request["public_api"])
    gpu = request["gpu"]
    accel = Accelerator.NONE if gpu == "CPU" else Accelerator(gpu)
    variant = Variant.DEFAULT if gpu == "CPU" else Variant.GPU
    shape = resolve_assign_shape(accel, high_mem=request["high_mem"] and gpu in HIGH_MEM_SUPPORTED)
    try:
        assignment = client.assign(UUID(request["notebook_hash"]), variant=variant, accelerator=accel, shape=shape)
    finally:
        client.session.close()
    proxy = assignment.runtime_proxy_info
    return SessionState(
        name=request["name"], endpoint=assignment.endpoint, token=proxy.token, url=proxy.url,
        token_expires_at=proxy.expires_at(), accelerator=accel.value, variant=variant.value,
        machine_shape=shape.name,
    ).model_dump(mode="json")


def short_exec(request):
    state = SessionState.model_validate(request["session"])
    runtime = ColabRuntime(state.url, state.token, kernel_id=state.kernel_id, session_id=state.session_id)
    secret = request["stdin"]
    try:
        if secret is None:
            outputs = runtime.execute_code(request["code"], timeout=request["timeout"])
        else:
            kernel = runtime.kernel_client
            sent = False

            def feed_input(message):
                nonlocal sent
                content = message["content"]
                if sent or not content.get("password") or content.get("prompt") != "Agent bootstrap token: ":
                    raise ColabError("unexpected_kernel_input_request")
                # jupyter-kernel-client 0.9.0 ignores the hook's return value.
                kernel._manager.client.input(secret)
                sent = True

            reply = kernel.execute(
                request["code"], timeout=request["timeout"], store_history=False,
                allow_stdin=True, stdin_hook=feed_input,
            )
            if not sent or reply.get("status") != "ok":
                raise ColabError("colab_agent_token_upload_failed")
            outputs = reply.get("outputs", [])
        if any(item.get("output_type") == "error" for item in outputs):
            raise ColabError("colab_exec_failed")
        stdout = "".join(item.get("text", "") for item in outputs if item.get("name") == "stdout")
        return {"stdout": stdout, "kernel_id": runtime.kernel_id, "session_id": runtime.session_id}
    finally:
        runtime.stop()


def ssh_guard(state_path, name, endpoint, *args):
    import typer
    from colab_cli import cli
    from colab_cli.commands import ssh

    def deny_creation(*_args, **_kwargs):
        typer.echo("[my-colab] Refusing to create an SSH runtime", err=True)
        raise typer.Exit(2)

    state = StateStore(state_path).get(name)
    if state is None or state.endpoint != endpoint:
        return 2
    # Guard the CLI's own fallback as well as the initial lookup.
    ssh._auto_create_session = deny_creation
    cli.app(args=list(args), prog_name="colab")
    return 0


def main():
    operation, *args = sys.argv[1:]
    if operation == "ssh":
        return ssh_guard(*args)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            payload = json.load(sys.stdin)
            result = {"assign": assign, "exec": short_exec}[operation](payload)
    except Exception as exc:
        error = classify(exc)
        print(json.dumps({"error": error.code, "status": error.status}))
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
