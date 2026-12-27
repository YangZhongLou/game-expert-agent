"""Google Antigravity Python SDK 执行器适配器（延迟导入可选依赖 google-antigravity）。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from game_expert_agent.engines.base import GuardrailSpec
from game_expert_agent.hooks import check_shell_command, check_write_path


def make_tool_guard(
    project_root: str | Path,
    allowed_paths: Sequence[str] | None = None,
    *,
    read_only: bool = False,
    guardrail: GuardrailSpec | None = None,
) -> Callable[[str, Mapping[str, Any]], tuple[bool, str]]:
    """构造复用了不可变 hooks.py 的工具调用前守卫回调。"""
    root = Path(project_root).resolve()
    effective_allow = [] if read_only else allowed_paths

    def guard(tool_name: str, args: Mapping[str, Any]) -> tuple[bool, str]:
        name = tool_name.strip().lower()
        if name in ("write_file", "edit_file", "write", "edit", "delete"):
            raw_path = args.get("Path") or args.get("path") or args.get("file_path") or args.get("TargetFile")
            if not raw_path:
                return False, "缺少目标写入路径"
            return check_write_path(root, str(raw_path), allowed_paths=effective_allow, guardrail=guardrail)
        if name in ("run_command", "shell", "bash"):
            cmd = str(args.get("CommandLine") or args.get("command") or "")
            return check_shell_command(cmd, guardrail=guardrail)
        return True, "ok"

    return guard


def _extract_json_payload(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    try:
        loaded = json.loads(text)
        if isinstance(loaded, dict):
            return loaded
    except json.JSONDecodeError:
        pass
    fenced = list(re.finditer(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE))
    if fenced:
        loaded = json.loads(fenced[-1].group(1))
        if isinstance(loaded, dict):
            return loaded
    start, end = text.find("{"), text.rfind("}")
    if start != -1 and end > start:
        loaded = json.loads(text[start : end + 1])
        if isinstance(loaded, dict):
            return loaded
    raise RuntimeError(f"无法从 Antigravity SDK 输出解析 JSON 对象：{text[:200]}")


def _load_antigravity_sdk() -> tuple[Any, Any, Any]:
    try:
        from google.antigravity import Agent, CapabilitiesConfig, LocalAgentConfig
    except ImportError as exc:
        raise RuntimeError(
            "未安装可选依赖 google-antigravity，请先执行: "
            "pip install google-antigravity 或 pip install game-expert-agent[antigravity]"
        ) from exc
    return Agent, LocalAgentConfig, CapabilitiesConfig


def build_antigravity_step_executor(
    project_path: str | Path,
    *,
    stage_models: Mapping[str, str] | None = None,
    models_config: str | Path | None = None,
    budget_usd: float | None = None,
    runner_fn: Callable[..., dict[str, Any]] | None = None,
) -> Callable[[str, dict[str, Any]], dict[str, Any]]:
    """构建面向 pipeline.py 的 Google Antigravity SDK 步骤执行器。"""
    from game_expert_agent.pipeline import load_stage_models

    default_root = Path(project_path).resolve()
    resolved_cfg = load_stage_models("antigravity", config_path=models_config, overrides=stage_models)

    def execute(stage: str, context: dict[str, Any]) -> dict[str, Any]:
        target_root = Path(context.get("worktree_path") or context.get("project_root") or default_root).resolve()
        read_only = bool(context.get("read_only")) or stage == "plan"
        allowed_paths = context.get("allowed_paths")
        guard = make_tool_guard(target_root, allowed_paths=allowed_paths, read_only=read_only)
        raw_model = resolved_cfg.get(stage) or resolved_cfg.get("default")
        stage_model = str(raw_model).strip() if isinstance(raw_model, str) and raw_model.strip() else None

        if runner_fn is not None:
            result = runner_fn(stage, context, model=stage_model, budget_usd=budget_usd, guard=guard)
            if not isinstance(result, dict):
                raise RuntimeError("antigravity runner_fn 必须返回 dict")
        else:
            agent_cls, config_cls, caps_cls = _load_antigravity_sdk()
            prompt_parts = [
                f"You are executing stage `{stage}` of game-expert-agent (engine={context.get('engine', 'generic')}).",
            ]
            if context.get("role"):
                prompt_parts.append(f"Role: {context['role']} (studio={context.get('studio') or 'default'})")
            if context.get("role_prompt"):
                prompt_parts.append(str(context["role_prompt"]))
            prompt_parts.append(
                "Return ONLY one JSON object with keys: "
                "allowed_paths (list[str]), touched_paths (list[str]), "
                "needs_clarification (bool), questions (list[str]), summary (str)."
            )
            prompt_parts.append(f"Context:\n{json.dumps(context, ensure_ascii=False)}")
            prompt = "\n\n".join(prompt_parts)

            async def _invoke() -> str:
                cfg_kwargs: dict[str, Any] = {
                    "system_instructions": str(context.get("knowledge_prompt") or ""),
                    "workspaces": [target_root.as_posix()],
                }
                if not read_only:
                    cfg_kwargs["capabilities"] = caps_cls()
                if stage_model:
                    cfg_kwargs["model"] = stage_model
                async with agent_cls(config_cls(**cfg_kwargs)) as agent:
                    response = await agent.chat(prompt)
                    chunks: list[str] = []
                    async for token in response:
                        chunks.append(str(token))
                    return "".join(chunks)

            raw_output = asyncio.run(_invoke())
            result = _extract_json_payload(raw_output)

        # 执行器返回后再次通过 hooks.py 复核 touched_paths。
        for touched in result.get("touched_paths") or ():
            ok, reason = guard("edit_file", {"Path": str(touched)})
            if not ok:
                raise PermissionError(f"Antigravity 执行器越权写入被拦截：{reason}")
        return result

    return execute
