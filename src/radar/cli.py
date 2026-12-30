"""Command line for the Innovation Radar.

Generation and delivery are separate commands. A run that fails to send can be
retried without paying for, or changing, the report.
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from rich.console import Console

from ..ai.client import create_ai_client
from ..cli.logging import configure_logging
from ..models import Config, RadarConfig, configured_models
from ..services.email import EmailManager
from ..storage.manager import StorageManager
from .pipeline import RadarError, RadarPipeline
from .render import render, save_post
from .state import RadarState

console = Console(stderr=True, highlight=False)


def say(message: str) -> None:
    console.print(f"[radar] {message}", markup=False)


def radar_settings(config: Config) -> RadarConfig:
    return config.radar or RadarConfig()


def markdown_for(config: Config, report) -> str:
    radar = radar_settings(config)
    return render(report, projects=radar.projects, tools=radar.tools, github=radar.github)


def recipients(config: Config) -> list[str]:
    values = os.getenv(radar_settings(config).recipients_env, "").replace(";", ",").split(",")
    return [value.strip() for value in values if value.strip()]


def email_problems(config: Config) -> list[str]:
    """Name missing settings without printing any values."""
    if not config.email or not config.email.enabled:
        return ["email.enabled is false in the config"]
    problems = []
    if "@" not in config.email.email_address:
        problems.append("the sender address (RADAR_SMTP_USER) is missing or is not an email address")
    if not os.getenv(config.email.password_env):
        problems.append(f"{config.email.password_env} is not set")
    if not recipients(config) or any("@" not in address for address in recipients(config)):
        problems.append(f"{radar_settings(config).recipients_env} is missing or invalid")
    return problems


def send(config: Config, subject: str, markdown: str) -> int:
    if problems := email_problems(config):
        raise RadarError("Email is not configured: " + "; ".join(problems))
    addresses = recipients(config)
    sent = EmailManager(config.email, console=console).send_daily_summary(markdown, subject, addresses)
    if sent < len(addresses):
        # A partial send is recorded as delivered, so that a retry cannot repeat it.
        say(f"WARNING: SMTP accepted {sent} of {len(addresses)} recipients")
    if not sent:
        raise RadarError("The SMTP server did not accept the message; see the error above")
    return sent


def command_generate(config: Config, state: RadarState, day: str, force: bool) -> None:
    if state.load_report(day) and not force:
        say(f"report for {day} already exists; keeping it (use --force to replace it)")
        return
    report = asyncio.run(RadarPipeline(config, state, console).run(day))
    say(f"report for {day} saved with {len(report.discoveries)} discoveries")


def command_send(config: Config, state: RadarState, day: str, force: bool) -> None:
    if day in state.deliveries and not force:
        say(f"report for {day} was already delivered at {state.deliveries[day]['sent_at']}; not sending again")
        return
    report = state.load_report(day)
    if report is None:
        raise RadarError(f"There is no report for {day}; run generate first")
    sent = send(config, f"Innovation Radar {day}: {report.top.name}", markdown_for(config, report))
    state.mark_delivered(day, sent, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    say(f"report for {day} accepted by the SMTP server for {sent} recipient(s)")


def command_site(config: Config, state: RadarState, posts: Path) -> None:
    days = state.report_days()
    for day in days:
        report = state.load_report(day)
        save_post(report, markdown_for(config, report), posts)
    say(f"wrote {len(days)} dashboard post(s) to {posts}")


async def check_ai(config: Config) -> None:
    answer = await create_ai_client(config.ai).complete(system="Return JSON only.", user='Return {"ok": true}.')
    if "ok" not in answer:
        raise RadarError("The AI provider answered, but not with the requested JSON")


def command_check(config: Config, online: bool) -> None:
    problems = [] if not (config.email and config.email.enabled) else email_problems(config)
    keys = [model.api_key_env for model in configured_models(config.ai) if model.api_key_env]
    if keys and not any(os.getenv(key) for key in keys):
        problems.append(f"no AI key is set (expected one of: {', '.join(keys)})")
    elif online:
        try:
            asyncio.run(check_ai(config))
            say("AI provider answered")
        except Exception as exc:
            problems.append(f"the AI provider test failed: {type(exc).__name__}")
    for problem in problems:
        say(f"PROBLEM: {problem}")
    if problems:
        raise RadarError(f"{len(problems)} configuration problem(s) found")
    say("configuration is valid")


def main() -> None:
    parser = argparse.ArgumentParser(prog="horizon-radar", description="Daily Innovation Radar report")
    parser.add_argument("-c", "--config", default="data/config.radar.json")
    parser.add_argument("--state-dir", type=Path, default=Path("data/radar"))
    parser.add_argument("--date", help="Report date, YYYY-MM-DD (default: today in the configured timezone)")
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check", help="Validate configuration and credentials")
    check.add_argument("--online", action="store_true", help="Also send a tiny AI request")
    for name, text in (("generate", "Create the report"), ("send", "Email the report once")):
        commands.add_parser(name, help=text).add_argument("--force", action="store_true")
    commands.add_parser("test-email", help="Send a short test message")
    commands.add_parser("show", help="Print the report as Markdown")
    site = commands.add_parser("site", help="Write all stored reports as dashboard posts")
    site.add_argument("--posts-dir", type=Path, default=Path("docs/_posts"))
    args = parser.parse_args()

    configure_logging(console, level="WARNING")
    load_dotenv()
    try:
        config = StorageManager("data", args.config).load_config()
        state = RadarState(args.state_dir)
        day = args.date or datetime.now(ZoneInfo(radar_settings(config).timezone)).date().isoformat()
        state.report_path(day)  # Validates the date before any work.
        match args.command:
            case "check":
                command_check(config, args.online)
            case "generate":
                command_generate(config, state, day, args.force)
            case "send":
                command_send(config, state, day, args.force)
            case "test-email":
                sent = send(config, "Innovation Radar test", "# Innovation Radar\n\nEmail delivery works.")
                say(f"test message accepted by the SMTP server for {sent} recipient(s)")
            case "show":
                report = state.load_report(day)
                if report is None:
                    raise RadarError(f"There is no report for {day}")
                sys.stdout.reconfigure(encoding="utf-8")
                print(markdown_for(config, report))
            case "site":
                command_site(config, state, args.posts_dir)
    except (RadarError, ValueError, OSError) as exc:
        say(f"ERROR: {exc}")
        sys.exit(1)


if __name__ == "__main__":
    main()
