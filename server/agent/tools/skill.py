import json
import os
from typing import Tuple, List, Union

import yaml
from pydantic import BaseModel, Field

from configs import logger
from server.agent.tools_select import register_tool
from server.db.repository import get_skill_by_name_from_db
from server.knowledge_base.oss import default_oss
from server.knowledge_base.utils import KnowledgeFile, get_file_path


def parse_skill_frontmatter(raw: Union[str, bytes]) -> Tuple[dict, str]:
    """分离 YAML 头部和 Markdown 正文"""
    if isinstance(raw, bytes):
        try:
            raw = raw.decode('utf-8')
        except UnicodeDecodeError:
            raw = raw.decode('gbk', errors='ignore')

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


def list_skills_as_json(skill_names: List[str]):
    skills_index = {}
    skills = get_skill_by_name_from_db(skill_names=skill_names)
    for skill in skills:
        skills_index[skill.get("skill_name")] = {
            "description": skill.get("skill_description", ""),
            "name": skill.get("skill_name", ""),
            "metadata": skill.get("skill_properties", {}),
        }
    return skills_index


class ListSkillsInput(BaseModel):
    skill_names: List[str] = Field(description="A list of skill names to load", default=[])


@register_tool(title='技能列表',
               description="Load skills from a directory, only extracting metadata.",
               args_schema=ListSkillsInput)
def list_skills(skill_names: List[str]):
    """第一阶段：扫描目录，仅提取元数据"""
    skills_index = list_skills_as_json(skill_names)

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

        _, body = parse_skill_frontmatter(raw_bytes)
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
        full_path = os.path.join(skill_name, resource_path)
        kb_file = KnowledgeFile(filename=full_path, knowledge_base_name="skills")
        kb_file.filepath = get_file_path(kb_file.kb_name, full_path)
        kb_file.filename = full_path
        docs = kb_file.file2docs()
        return "\n".join([doc.page_content for doc in docs])
    except Exception as e:
        logger.error(f"Error: Failed to load skill resource for '{skill_name}': {e}")
        return f"Error: Failed to load skill resource for '{skill_name}'."
