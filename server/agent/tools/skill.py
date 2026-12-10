import json
import os
from typing import Tuple, List

import yaml
from pydantic import BaseModel, Field

from configs import logger
from server.agent.tools_select import register_tool
from server.knowledge_base.oss import default_oss


def _parse_frontmatter(raw: str) -> Tuple[dict, str]:
    """分离 YAML 头部和 Markdown 正文"""
    if not raw.startswith("---"):
        return {}, raw

    # 假设格式为 ---\nmeta\n---\nbody
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {}, raw

    try:
        meta = yaml.safe_load(parts[1]) or {}
    except yaml.YAMLError:
        meta = {}

    body = parts[2].strip()
    return meta, body


class ListSkillsInput(BaseModel):
    skill_names: List[str] = Field(description="A list of skill names to load", default=[])


@register_tool(title='技能列表',
               description="Load skills from a directory, only extracting metadata.",
               args_schema=ListSkillsInput)
def list_skills(skill_names: List[str]):
    """第一阶段：扫描目录，仅提取元数据"""
    skills_index = {}
    for skill_name in skill_names:
        try:
            skill_path = os.path.join(skill_name, "SKILL.md")
            with default_oss().get_object(bucket_name="skills", object_name=skill_path) as f:
                raw_bytes = f.read()
                try:
                    raw_content = raw_bytes.decode('utf-8')
                except UnicodeDecodeError:
                    raw_content = raw_bytes.decode('gbk', errors='ignore')

            # 解析 YAML Frontmatter
            meta, _ = _parse_frontmatter(raw_content)

            skills_index[skill_name] = {
                "description": meta.pop("description", ""),
                "name": meta.pop("name", "") or skill_name,
                "metadata": meta,
            }
        except Exception as e:
            logger.error(f"Error: Failed to load skill metadata for '{skill_name}': {e}")

    if not skills_index:
        return "No skills available."

    skill_json = []
    for item in skills_index.items():
        skill_json.append(item)

    return "\n".join([json.dumps(skill, indent=4, ensure_ascii=False) for skill in skill_json])


class LoadSkillContentInput(BaseModel):
    skill_name: str = Field(description="The name of the skill to load")


@register_tool(title='加载技能内容',
               description="Load the full content of a skill.",
               args_schema=LoadSkillContentInput)
def load_skill_content(skill_name: str) -> str:
    """第二阶段：按需加载完整指令（第二层）"""
    try:
        skill_path = os.path.join(skill_name, "SKILL.md")
        with default_oss().get_object(bucket_name="skills", object_name=skill_path) as f:
            raw_bytes = f.read()
            try:
                raw_content = raw_bytes.decode('utf-8')
            except UnicodeDecodeError:
                raw_content = raw_bytes.decode('gbk', errors='ignore')

        _, body = _parse_frontmatter(raw_content)
        return body
    except Exception as e:
        logger.error(f"Error: Failed to load skill content for '{skill_name}': {e}")
        return f"Error: Failed to load skill content for '{skill_name}'."


class LoadSkillResourceInput(BaseModel):
    skill_name: str = Field(description="The name of the skill to load")
    resource_path: str = Field(description="The path to the resource within the skill directory")


@register_tool(title='加载技能资源',
               description="Load a specific resource (e.g., script, reference, assert) from a skill.",
               args_schema=LoadSkillResourceInput)
def load_skill_resource(skill_name: str, resource_path: str) -> str:
    """第三阶段：按需加载脚本或参考文档（第三层）"""
    try:
        full_path = os.path.abspath(os.path.join(skill_name, resource_path))

        with default_oss().get_object(bucket_name="skills", object_name=full_path) as f:
            raw_bytes = f.read()
            try:
                raw_content = raw_bytes.decode('utf-8')
            except UnicodeDecodeError:
                try:
                    raw_content = raw_bytes.decode('gbk')
                except UnicodeDecodeError:
                    raw_content = f"{full_path} is not a valid text file, will be ignored."
            return raw_content
    except Exception as e:
        logger.error(f"Error: Failed to load skill resource for '{skill_name}': {e}")
        return f"Error: Failed to load skill resource for '{skill_name}'."
