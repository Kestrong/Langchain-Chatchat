from sqlalchemy import Column, String, Integer, JSON

from server.db.base import Base


class ChatSkillModel(Base):
    """
    技能模型
    """
    __tablename__ = 'chat_skill'
    id = Column(Integer, primary_key=True, autoincrement=True, comment='ID')
    skill_name = Column(String(32), comment='技能名称', nullable=False, unique=True)
    skill_title = Column(String(64), comment='技能标题用于展示', nullable=False)
    skill_description = Column(String(2048), comment='技能描述')
    skill_properties = Column(JSON, default={}, comment='技能元数据')
    state = Column(String(3), default='0BT', server_default='0BT', comment='状态：0BF禁用，0BT启用')

    def __repr__(self):
        return f"<chat_skill(id='{self.id}', skill_name='{self.skill_name}', skill_title='{self.skill_title}', skill_description='{self.skill_description}', skill_properties='{self.skill_properties}', state='{self.state}')>"

    def dict(self):
        return {
            "id": self.id,
            "skill_name": self.skill_name,
            "skill_title": self.skill_title,
            "skill_description": self.skill_description,
            "skill_properties": self.skill_properties,
            "state": self.state
        }
