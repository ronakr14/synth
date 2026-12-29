"""``synth-web``: run the server and manage users."""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import typer

from synth_web import auth
from synth_web.app import DB_PATH, create_app
from synth_web.db import Database

app = typer.Typer(help="Synth web UI", no_args_is_help=True)

_HOME = typer.Option(None, "--home", envvar="SYNTH_HOME", help="Workspace holding clients/, master_files/ and .env (default: current folder)")


def _enter(home: Path | None) -> None:
    if home:
        os.chdir(home)
    if not (Path("master_files") / "master_data").is_dir():
        typer.echo(f"{Path.cwd()} is not a Synth workspace: master_files/master_data is missing.", err=True)
        raise typer.Exit(code=1)


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", help="Address to listen on; 0.0.0.0 for the network (needs a certificate)"),
    port: int = typer.Option(8000),
    certfile: Path = typer.Option(None, help="TLS certificate (PEM)"),
    keyfile: Path = typer.Option(None, help="TLS private key (PEM)"),
    behind_proxy: bool = typer.Option(False, help="HTTPS is terminated by a reverse proxy on this machine"),
    home: Path = _HOME,
) -> None:
    """Start the server."""
    import uvicorn

    if bool(certfile) != bool(keyfile):
        typer.echo("Give both --certfile and --keyfile, or neither.", err=True)
        raise typer.Exit(code=1)
    certfile, keyfile = (p.resolve() if p else None for p in (certfile, keyfile))
    local = host in ("127.0.0.1", "localhost", "::1")
    if not local and not certfile:
        typer.echo("Refusing to serve passwords over plain HTTP on the network. Use --certfile/--keyfile, "
                   "or listen on 127.0.0.1 behind an HTTPS proxy (--behind-proxy).", err=True)
        raise typer.Exit(code=1)
    _enter(home)
    if not Database(DB_PATH).one("SELECT id FROM users LIMIT 1"):
        typer.echo("No users yet. Create one first: synth-web create-user <name> --admin", err=True)
        raise typer.Exit(code=1)
    uvicorn.run(
        create_app(secure_cookies=bool(certfile) or behind_proxy),
        host=host, port=port, ssl_certfile=certfile, ssl_keyfile=keyfile,
        proxy_headers=behind_proxy, forwarded_allow_ips="127.0.0.1",
    )


@app.command("create-user")
def create_user(
    username: str,
    admin: bool = typer.Option(False, "--admin", help="Can manage users"),
    password: str = typer.Option(..., prompt=True, confirmation_prompt=True, hide_input=True),
    home: Path = _HOME,
) -> None:
    """Add a user (the password is asked for)."""
    _enter(home)
    try:
        Database(DB_PATH).execute(
            "INSERT INTO users (username, pw_hash, is_admin) VALUES (?, ?, ?)",
            username.strip(), auth.hash_password(password), int(admin),
        )
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1)
    except sqlite3.IntegrityError:
        typer.echo(f"User '{username}' already exists.", err=True)
        raise typer.Exit(code=1)
    typer.echo(f"Created user '{username}'.")


if __name__ == "__main__":
    app()
