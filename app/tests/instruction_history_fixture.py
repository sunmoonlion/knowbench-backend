"""Pre-retirement evidence. The current application cannot create these records."""

import hashlib

from sqlalchemy import text


async def instruction_row(repo, owner, source_id, version, name, content):
    return (
        (
            await repo.session.execute(
                text("""
        INSERT INTO workbench_registry_sources(owner_actor_id,source_id,version,kind,name,content,digest,registered_at)
        VALUES(:owner,:source,:version,'instruction',:name,:content,:digest,NULL)
        RETURNING source_id,version,kind,name,digest"""),
                {
                    "owner": owner,
                    "source": source_id,
                    "version": version,
                    "name": name,
                    "content": content,
                    "digest": "sha256:" + hashlib.sha256(content.encode()).hexdigest(),
                },
            )
        )
        .mappings()
        .one()
    )
