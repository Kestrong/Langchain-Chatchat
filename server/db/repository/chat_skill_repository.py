from typing import List

from sqlalchemy import func, or_

from server.db.models.chat_skill_model import ChatSkillModel
from server.db.session import with_session


@with_session
def add_skill_to_db(session, skill_name: str, skill_title: str, skill_description: str, skill_properties: dict = None,
                    state: str = '0BT'):
    """
    添加技能到数据库
    """

    skill_properties = skill_properties or {}

    skill = ChatSkillModel(
        skill_name=skill_name,
        skill_title=skill_title,
        skill_description=skill_description,
        skill_properties=skill_properties,
        state=state
    )
    session.add(skill)
    session.flush()
    return skill.id


@with_session
def update_skill_to_db(session, skill_id: int, skill_name: str, skill_title: str = None, skill_description: str = None,
                       skill_properties: dict = None, state: str = None):
    """
    更新数据库中的技能信息
    """

    if skill_id:
        skill: ChatSkillModel = session.query(ChatSkillModel).filter(ChatSkillModel.id == skill_id).first()
    elif skill_name:
        skill: ChatSkillModel = session.query(ChatSkillModel).filter(ChatSkillModel.skill_name == skill_name).first()
    else:
        raise ValueError("Either skill_id or skill_name must be provided")
    if skill is not None:
        skill.skill_title = skill_title or skill.skill_title
        skill.skill_description = skill_description or skill.skill_description
        skill.skill_properties = skill_properties or skill.skill_properties
        skill.state = state or skill.state
    else:
        raise ValueError("ChatSkill with id {} does not exist".format(skill_id))
    return skill.id


@with_session
def delete_skill_from_db(session, skill_id: int):
    """
    从数据库中删除技能
    """
    session.query(ChatSkillModel).filter(ChatSkillModel.id == skill_id).delete()
    return skill_id


@with_session
def get_skill_from_db(session, page: int = 1, size: int = 10, keyword: str = None):
    """
    分页查询技能列表，支持关键词搜索
    """
    page_size = abs(size)
    page_num = max(page, 1)
    offset = (page_num - 1) * page_size

    filters = [ChatSkillModel.state == '0BT']
    if keyword is not None and keyword.strip() != '':
        # 在名称和标题中进行模糊搜索
        filters.append(or_(
            ChatSkillModel.skill_name.ilike('%{}%'.format(keyword)),
            ChatSkillModel.skill_title.ilike('%{}%'.format(keyword))
        ))

    skills = (session.query(ChatSkillModel)
              .filter(*filters)
              .offset(offset)
              .limit(page_size)
              .all())

    total = session.query(func.count(ChatSkillModel.id)).filter(*filters).scalar()

    data = []
    for skill in skills:
        data.append(skill.dict())

    return data, total


@with_session
def get_skill_detail_from_db(session, skill_id: int):
    """
    获取技能详情
    """
    filters = [ChatSkillModel.state == '0BT', ChatSkillModel.id == skill_id]
    skill: ChatSkillModel = session.query(ChatSkillModel).filter(*filters).first()
    if skill is None:
        return None
    return skill.dict()


@with_session
def get_skill_by_name_from_db(session, skill_names: List[str]):
    """
    根据英文名称获取技能信息
    """
    if not skill_names:
        return []
    filters = [ChatSkillModel.state == '0BT', ChatSkillModel.skill_name.in_(skill_names)]
    skills: List[ChatSkillModel] = session.query(ChatSkillModel).filter(*filters).all()
    if not skills:
        return []
    return [skill.dict() for skill in skills]
