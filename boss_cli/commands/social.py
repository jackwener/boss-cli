"""Social commands: chat, greet, batch-greet."""

from __future__ import annotations

import json
import logging
import time

import click
from rich.table import Table

from ..client import resolve_city
from ..constants import DEGREE_CODES, EXP_CODES, SALARY_CODES
from ..exceptions import BossApiError
from ..index_cache import get_job_by_index
from ._common import (
    console,
    handle_command,
    require_auth,
    run_client_action,
    structured_output_options,
)

logger = logging.getLogger(__name__)


def _resolve_job_reference(job_ref: str) -> tuple[str, str, str, str, str]:
    """Resolve a cached index or explicit securityId into API identifiers."""
    job = get_job_by_index(int(job_ref)) if job_ref.isdigit() else None
    if job:
        city_name = job.get("cityName", "")
        return (
            job.get("securityId", ""),
            job.get("encryptJobId", ""),
            job.get("expectId", ""),
            job.get("lid", ""),
            resolve_city(city_name) if city_name else "",
        )
    return job_ref, "", "", "", ""


def _confirm_interactive(action: str, yes: bool, payload: dict[str, str | int]) -> bool:
    if yes:
        return True
    console.print("[bold]即将提交:[/bold]")
    for key, value in payload.items():
        console.print(f"  [dim]{key}[/dim]: {value}")
    return bool(click.confirm(f"确定{action}吗?"))


def _validate_feedback_args(reason_code: int, text: str) -> None:
    if reason_code == 5 and not text:
        raise click.UsageError("选择“其他反馈”(code=5) 时必须提供 --text")
    if text and len(text) > 50:
        raise click.UsageError("--text 最长 50 个字符")


@click.command("chat")
@structured_output_options
def chat_list(as_json: bool, as_yaml: bool) -> None:
    """查看沟通过的 Boss 列表"""
    cred = require_auth()

    def _render(data: dict) -> None:
        friend_list = data.get("result", data.get("friendList", []))

        if not friend_list:
            console.print("[yellow]暂无沟通记录[/yellow]")
            return

        table = Table(title=f"💬 沟通列表 ({len(friend_list)} 个)", show_lines=True)
        table.add_column("#", style="dim", width=3)
        table.add_column("Boss", style="bold cyan", max_width=15)
        table.add_column("公司", style="green", max_width=20)
        table.add_column("职位", max_width=25)
        table.add_column("最近消息", style="dim", max_width=30)

        for i, friend in enumerate(friend_list, 1):
            table.add_row(
                str(i),
                friend.get("name", friend.get("bossName", "-")),
                friend.get("brandName", "-"),
                friend.get("jobName", "-"),
                friend.get("lastMsg", friend.get("lastText", "-")),
            )

        console.print(table)

    handle_command(cred, action=lambda c: c.get_friend_list(), render=_render, as_json=as_json, as_yaml=as_yaml)


@click.command()
@click.argument("security_id")
@click.option("--lid", default="", help="Lid parameter from search results")
@structured_output_options
def greet(security_id: str, lid: str, as_json: bool, as_yaml: bool) -> None:
    """向 Boss 打招呼 / 投递简历 (需要 securityId)"""
    cred = require_auth()

    def _action(c):
        return c.add_friend(security_id=security_id, lid=lid)

    def _render(data: dict) -> None:
        console.print("[green]✅ 打招呼成功！[/green]")
        if data:
            click.echo(json.dumps(data, indent=2, ensure_ascii=False))

    handle_command(cred, action=_action, render=_render, as_json=as_json, as_yaml=as_yaml)


@click.command("batch-greet")
@click.argument("keyword")
@click.option("-c", "--city", default="全国", help="城市名称或代码")
@click.option("-n", "--count", default=5, type=int, help="打招呼数量 (默认: 5)")
@click.option("--salary", type=click.Choice(list(SALARY_CODES.keys())), help="薪资筛选")
@click.option("--exp", type=click.Choice(list(EXP_CODES.keys())), help="工作经验筛选")
@click.option("--degree", type=click.Choice(list(DEGREE_CODES.keys())), help="学历筛选")
@click.option("--dry-run", is_flag=True, help="仅预览，不实际发送")
@click.option("-y", "--yes", is_flag=True, help="跳过确认提示")
def batch_greet(keyword: str, city: str, count: int, salary: str | None, exp: str | None, degree: str | None, dry_run: bool, yes: bool) -> None:
    """批量向搜索结果中的 Boss 打招呼

    例: boss batch-greet "golang" --city 杭州 -n 10 --salary 20-30K
    """
    cred = require_auth()

    city_code = resolve_city(city)
    salary_code = SALARY_CODES.get(salary) if salary else None
    exp_code = EXP_CODES.get(exp) if exp else None
    degree_code = DEGREE_CODES.get(degree) if degree else None

    try:
        data = run_client_action(
            cred,
            lambda client: client.search_jobs(
                query=keyword,
                city=city_code,
                experience=exp_code,
                degree=degree_code,
                salary=salary_code,
            ),
        )

        job_list = data.get("jobList", [])
        if not job_list:
            console.print("[yellow]没有找到匹配的职位[/yellow]")
            return

        targets = job_list[:count]

        # Preview table
        table = Table(title=f"🎯 将向以下 {len(targets)} 个职位打招呼", show_lines=True)
        table.add_column("#", style="dim", width=3)
        table.add_column("职位", style="bold cyan", max_width=25)
        table.add_column("公司", style="green", max_width=20)
        table.add_column("薪资", style="yellow", max_width=12)

        for i, job in enumerate(targets, 1):
            table.add_row(str(i), job.get("jobName", "-"), job.get("brandName", "-"), job.get("salaryDesc", "-"))

        console.print(table)

        if dry_run:
            console.print("\n  [dim]📋 预览模式，未实际发送[/dim]")
            return

        if not yes:
            confirm = click.confirm(f"\n确定向 {len(targets)} 个职位打招呼吗?")
            if not confirm:
                console.print("[dim]已取消[/dim]")
                return

        # Send greetings with auth auto-refresh on every request.
        success = 0
        for i, job in enumerate(targets, 1):
            security_id = job.get("securityId", "")
            lid = job.get("lid", "")
            job_name = job.get("jobName", "?")
            brand = job.get("brandName", "?")

            if not security_id:
                console.print(f"  [{i}] [yellow]跳过 {job_name} (无 securityId)[/yellow]")
                continue

            try:
                run_client_action(
                    cred,
                    lambda client, security_id=security_id, lid=lid: client.add_friend(
                        security_id=security_id,
                        lid=lid,
                    ),
                )
                console.print(f"  [{i}] [green]✅ {job_name} @ {brand}[/green]")
                success += 1
            except BossApiError as e:
                console.print(f"  [{i}] [red]❌ {job_name}: {e}[/red]")

            # Explicit rate-limit delay between greetings to avoid detection
            if i < len(targets):
                time.sleep(1.5)

        console.print(f"\n[bold]完成: {success}/{len(targets)} 个打招呼成功[/bold]")

    except BossApiError as exc:
        console.print(f"[red]❌ 搜索失败: {exc}[/red]")
        raise SystemExit(1) from None


@click.command()
@click.argument("job_ref", metavar="<index|securityId>")
@click.option("--remove", is_flag=True, help="取消感兴趣")
@click.option("--yes", "-y", is_flag=True, help="跳过确认提示")
@structured_output_options
def interest(
    job_ref: str,
    remove: bool,
    yes: bool,
    as_json: bool,
    as_yaml: bool,
) -> None:
    """标记职位为感兴趣；搜索后可使用编号 (例: boss interest 3)"""
    cred = require_auth()
    security_id, encrypt_job_id, expect_id, lid, _ = _resolve_job_reference(job_ref)
    if not security_id:
        console.print("[red]❌ 缺少 securityId[/red]")
        raise SystemExit(1)

    payload = {
        "securityId": security_id,
        "jobId": encrypt_job_id or "-",
        "expectId": expect_id or "-",
        "lid": lid or "-",
        "flag": 0 if remove else 1,
    }
    if not _confirm_interactive("取消感兴趣" if remove else "标记感兴趣", yes, payload):
        console.print("[dim]已取消[/dim]")
        return

    def _action(client):
        return client.mark_interest(
            security_id=security_id,
            encrypt_job_id=encrypt_job_id,
            expect_id=expect_id,
            lid=lid,
            interested=not remove,
        )

    def _render(data: dict) -> None:
        console.print("[green]✅ 已取消感兴趣[/green]" if remove else "[green]✅ 已标记感兴趣[/green]")
        if data:
            click.echo(json.dumps(data, indent=2, ensure_ascii=False))

    handle_command(cred, action=_action, render=_render, as_json=as_json, as_yaml=as_yaml)


@click.command("not-interested")
@click.argument("job_ref", metavar="<index|securityId>")
@click.option("--reason", type=int, help="不合适原因 code (5 表示其他反馈)")
@click.option("--text", help="其他反馈内容，最长 50 个字符")
@click.option("--yes", "-y", is_flag=True, help="跳过确认提示")
@structured_output_options
def not_interested(
    job_ref: str,
    reason: int | None,
    text: str | None,
    yes: bool,
    as_json: bool,
    as_yaml: bool,
) -> None:
    """标记职位为不合适/不感兴趣；搜索后可使用编号"""
    cred = require_auth()
    if reason is not None:
        _validate_feedback_args(reason, text or "")

    security_id, _, encrypt_expect_id, lid, city = _resolve_job_reference(job_ref)
    if not security_id:
        console.print("[red]❌ 缺少 securityId[/red]")
        raise SystemExit(1)

    selected_reason = reason
    if selected_reason is None:
        def _action(client):
            return client.get_negative_feedback_reasons(
                security_id=security_id,
                city=city,
            )

        try:
            reason_data = run_client_action(
                cred,
                _action,
            )
        except BossApiError as exc:
            console.print(f"[red]❌ 获取原因失败: {exc}[/red]")
            raise SystemExit(1) from None

        options: list[dict] = []
        for item in reason_data.get("result", []):
            if item.get("code") == 5:
                continue
            content = (item.get("text") or {}).get("content", str(item.get("code")))
            options.append({"code": int(item.get("code")), "content": content})

        if not options:
            console.print("[yellow]未获取到可选原因，请使用 --reason 或 --text[/yellow]")
            raise SystemExit(1)

        table = Table(title="请选择不合适原因")
        table.add_column("#", style="dim", width=3)
        table.add_column("原因", style="cyan")
        for index, option in enumerate(options, 1):
            table.add_row(str(index), option["content"])
        console.print(table)

        choice = click.prompt("输入编号", type=click.IntRange(1, len(options)))
        selected_reason = options[choice - 1]["code"]

    _validate_feedback_args(selected_reason, text or "")

    payload = {
        "securityId": security_id,
        "lid": lid or "-",
        "encryptExpectId": encrypt_expect_id or "-",
        "code": selected_reason,
        "feedbackReason": text or ("-" if selected_reason != 5 else ""),
    }
    if not _confirm_interactive("标记不合适", yes, payload):
        console.print("[dim]已取消[/dim]")
        return

    def save_action(client):
        return client.save_negative_feedback(
            security_id=security_id,
            encrypt_expect_id=encrypt_expect_id,
            lid=lid,
            reason_code=selected_reason,
            feedback_reason=text or "",
        )

    def _render(data: dict) -> None:
        console.print("[green]✅ 已标记为不合适[/green]")
        if data:
            click.echo(json.dumps(data, indent=2, ensure_ascii=False))

    handle_command(
        cred,
        action=save_action,
        render=_render,
        as_json=as_json,
        as_yaml=as_yaml,
        runner=run_client_action,
    )
