from __future__ import annotations

import importlib
import importlib.util
import inspect
import os
import re
import sys
from pathlib import Path
from string import Formatter
from typing import Any, Dict, Sequence
import warnings
from tableagent.logger import get_logger
from tableagent.utils import get_project_root


log = get_logger(__name__)

class PromptsTemplateGenerator:
    ANSWER_SUFFIX = ".(Answer in {lang}!!!)"

    # ---------- Init ----------
    def __init__(
        self,
        output_language: str,
        *,
        python_modules: Sequence[str] | None = None,
        template_dirs: Sequence[str] | None = None,
    ) -> None:
        """
        Parameters
        ----------
        output_language : str
            The language in which the model should answer finally.
        python_modules : Sequence[str] | None, optional
            A list of module names to be scanned (can be more than one).
        template_dirs : Sequence[str] | None, optional
            A list of directory paths to scan for template files.
        """
        self.output_language = output_language
        self.templates: Dict[str, str] = {}
        self.json_form_templates: Dict[str, str] = {}
        self.code_debug_templates: Dict[str, str] = {}
        self.operator_templates: Dict[str, Dict] = {}

        # 加载模块
        if python_modules:
            self._load_python_templates(python_modules)
        
        # 加载目录中的文件
        if template_dirs:
            self._load_from_directories(template_dirs)

    # ---------- Safe formatter ----------
    @staticmethod
    def _safe_format(tpl: str, **kwargs) -> str:
        class _Missing(dict):
            def __missing__(self, k):
                return "{" + k + "}"

        try:
            return Formatter().vformat(tpl, [], _Missing(**kwargs))
        except Exception:
            for k in re.findall(r"{(.*?)}", tpl):
                tpl = tpl.replace("{" + k + "}", str(kwargs.get(k, "{"+k+"}")))
            return tpl

    # ---------- 新增：从目录加载 ----------
    def _load_from_directories(self, dirs: Sequence[str]) -> None:
        """
        扫描指定目录并加载模板。

        - `pt_*.py`：作为 Python 模块动态加载
        - 其他普通文件：按"文件名 => 模板内容"的方式加载为纯文本模板
        """
        for dir_path in dirs:
            path = Path(dir_path)
            if not path.exists() or not path.is_dir():
                warnings.warn(f"Template directory not found: {dir_path}")
                continue
            
            # 查找所有 pt_*.py 文件
            for file_path in path.glob("pt_*.py"):
                self._load_file_as_module(file_path)

            # 加载纯文本模板（例如：greeter_system / greeter_task）
            for file_path in path.iterdir():
                if not file_path.is_file():
                    continue

                # 避免重复加载：pt_*.py 已经由上面处理
                if file_path.name.startswith("pt_") and file_path.suffix == ".py":
                    continue

                # 跳过隐藏文件/常见无关文件
                if file_path.name.startswith("."):
                    continue

                # 跳过 python 源文件，避免误把 .py 当作模板文本
                if file_path.suffix == ".py":
                    continue

                self._load_text_template_file(file_path)

    def _load_text_template_file(self, file_path: Path) -> None:
        """将普通文件作为模板加载，键名为文件名（含后缀则包含后缀）。"""
        template_key = file_path.name

        # 兼容无扩展名文件，以及 .txt/.md 等文本文件
        try:
            try:
                content = file_path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                content = file_path.read_text(encoding="utf-8-sig")
        except Exception as e:
            warnings.warn(f"Failed to load template file {file_path}: {e}")
            return

        # 去掉文件末尾多余空白，减少提示词噪声
        content = content.rstrip()

        self.templates[template_key] = content

    def _load_file_as_module(self, file_path: Path) -> None:
        """
        动态加载单个 Python 文件作为模块
        """
        module_name = f"_dynamic_template_{file_path.stem}"
        
        try:
            spec = importlib.util.spec_from_file_location(module_name, file_path)
            if spec and spec.loader:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[module_name] = mod
                spec.loader.exec_module(mod)
                
                # 收集该文件的模板
                
                # 1. 类属性
                for _, cls in inspect.getmembers(mod, inspect.isclass):
                    if cls.__module__ != module_name:
                        continue
                    self._collect_from_mapping(vars(cls))
                
                # 2. 顶层变量
                self._collect_from_mapping(vars(mod))
                
        except Exception as e:
            warnings.warn(f"Failed to load template file {file_path}: {e}")

    def _load_python_templates(self, modules: Sequence[str]) -> None:
        """
        Scan all classes and top-level variables in the given modules
        """
        for mod_name in modules:
            try:
                if __package__:
                    mod = importlib.import_module(f'.{mod_name}', package=__package__)
                else:
                    try:
                        mod = importlib.import_module(f'tableagent.prompts.{mod_name}')
                    except ImportError:
                        mod = importlib.import_module(mod_name)
                
                for _, cls in inspect.getmembers(mod, inspect.isclass):
                    if cls.__module__ != mod.__name__:
                        continue
                    self._collect_from_mapping(vars(cls))

                # 2. Top-level variables
                self._collect_from_mapping(vars(mod))
                
            except ImportError as e:
                warnings.warn(f"Failed to import module {mod_name}: {e}")


    def _collect_from_mapping(self, mapping: dict) -> None:
        """
        收集模板
        
        Parameters
        ----------
        mapping : dict
            包含模板的字典（通常是 vars(cls) 或 vars(mod)）
        """
        for attr, value in mapping.items():
            if attr.startswith("_"):
                continue
            
            # ---- operator dict ----
            if attr == "operator_templates" and isinstance(value, dict):
                self.operator_templates.update(value)
                continue
            
            # ---- string templates ----
            if not isinstance(value, str):
                continue
            
            # 处理不同类型的模板
            if attr.startswith("system_prompt_for_") or attr.startswith("task_prompt_for_"):
                self.templates[attr] = value
                
            elif attr.startswith("json_form_template_for_"):
                key = attr.replace("json_form_template_for_", "")
                full_key = f"json_form:{key}"
                self.json_form_templates[key] = value
                
            elif attr.startswith("code_debug_template_for_"):
                key = attr.replace("code_debug_template_for_", "")
                full_key = f"code_debug:{key}"
                self.code_debug_templates[key] = value
                
            else:
                # 其他字符串也收录到 templates
                self.templates[attr] = value

    # ---------- 其余方法保持不变 ----------
    def render(self, template_name: str, *, add_suffix: bool = False, **kwargs) -> str:
        if template_name not in self.templates:
            raise ValueError(f"Template '{template_name}' not found")
        txt = self._safe_format(self.templates[template_name], **kwargs)
        return txt + (self.ANSWER_SUFFIX.format(lang=self.output_language) if add_suffix else "")

    def render_json_form(self, template_name: str, *, add_suffix=False, **kwargs) -> str:
        if template_name not in self.json_form_templates:
            raise ValueError(f"JSON-form template '{template_name}' not found")
        txt = self._safe_format(self.json_form_templates[template_name], **kwargs)
        return txt + (self.ANSWER_SUFFIX.format(lang=self.output_language) if add_suffix else "")

    def render_code_debug(self, template_name: str, *, add_suffix=False, **kwargs) -> str:
        if template_name not in self.code_debug_templates:
            raise ValueError(f"Code-debug template '{template_name}' not found")
        txt = self._safe_format(self.code_debug_templates[template_name], **kwargs)
        return txt + (self.ANSWER_SUFFIX.format(lang=self.output_language) if add_suffix else "")

    def render_operator_prompt(
        self,
        operator_name: str,
        prompt_type: str = "task",
        language: str | None = None,
        *,
        add_suffix: bool = False,
        **kwargs,
    ) -> str:
        lang = language or self.output_language
        op = self.operator_templates.get(operator_name)
        if not op:
            raise ValueError(f"Operator '{operator_name}' not found")
        try:
            tpl = op["prompts"][lang][prompt_type]
        except KeyError:
            raise KeyError(
                f"Missing prompt (operator={operator_name}, lang={lang}, type={prompt_type})"
            )
        txt = self._safe_format(tpl, **kwargs)
        return txt + (self.ANSWER_SUFFIX.format(lang=lang) if add_suffix else "")

    def add_sys_template(self, name: str, template: str) -> None:
        self.templates[f"system_prompt_for_{name}"] = template

    def add_task_template(self, name: str, template: str) -> None:
        self.templates[f"task_prompt_for_{name}"] = template

    def add_json_form_template(self, task_name: str, template: str | dict) -> None:
        if isinstance(template, dict):
            import json
            template = json.dumps(template, ensure_ascii=False, indent=2)
        self.json_form_templates[task_name] = template