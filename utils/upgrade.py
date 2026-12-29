import filecmp
import os
import secrets
import shutil
import sqlite3
from contextlib import closing
from sqlalchemy import inspect
from __init__ import db, __version__
from utils.logger import log

def upgrade_database():
	"""
	Bring a database from an older version up to date. Runs on every start, before create_all.
	A new model column needs no code here if it is nullable or has a plain default.
	Add a step to convert_data only if existing rows need something else.
	"""
	import models

	if not missing_columns(db.engine):
		return

	path = db.engine.url.database
	backup = os.path.join(os.path.dirname(path), f"flowcase-before-{__version__}.db")
	with closing(sqlite3.connect(path)) as source, closing(sqlite3.connect(backup)) as target:
		source.backup(target)

	with db.engine.connect() as connection:
		# Python's sqlite3 does not open a transaction for ALTER TABLE by itself. Without one, a crash could leave half an upgrade
		connection.exec_driver_sql("BEGIN IMMEDIATE")
		added = missing_columns(connection)
		for column in added:
			add_column(connection, column)
		warnings = convert_data(connection, {f"{column.table.name}.{column.name}" for column in added})
		connection.commit()

	log("INFO", f"Upgraded the database to version {__version__}. The old one was saved as data/{os.path.basename(backup)}")
	for warning in warnings:
		log("WARNING", warning)

def missing_columns(bind):
	inspector = inspect(bind)
	missing = []
	for table in db.metadata.sorted_tables:
		if inspector.has_table(table.name):  # create_all adds whole tables
			existing = {column["name"] for column in inspector.get_columns(table.name)}
			missing += [column for column in table.columns if column.name not in existing]
	return missing

def add_column(connection, column):
	name = f"{column.table.name}.{column.name}"
	definition = column.type.compile(connection.dialect)
	if not column.nullable:
		if name == "user.auth_token":
			default = "''"  # convert_data gives every user their own
		elif column.default is not None and column.default.is_scalar:
			default = column.type.literal_processor(connection.dialect)(column.default.arg)
		else:
			raise RuntimeError(f"This database cannot be upgraded: {name} is missing. Versions before 0.2.0 are not supported. Nothing was changed.")
		definition += f" NOT NULL DEFAULT {default}"
	connection.exec_driver_sql(f'ALTER TABLE "{column.table.name}" ADD COLUMN "{column.name}" {definition}')

def convert_data(connection, added):
	"""Give existing rows the values the new version expects. `added` has the new columns as "table.column". Returns warnings for the admin."""
	run = connection.exec_driver_sql
	warnings = []

	if "user.auth_token" in added:  # before 0.3.0
		for (user_id,) in run('SELECT id FROM "user"').fetchall():
			run('UPDATE "user" SET auth_token = ? WHERE id = ?', (secrets.token_urlsafe(48), user_id))
		# Groups were stored as ["id","id"]
		run("""UPDATE "user" SET groups = replace(replace(replace(replace(groups, '[', ''), ']', ''), '"', ''), ' ', '')""")

	if "user.protected" in added:
		# Without a protected user, /setup would let any visitor create a new admin
		run("""UPDATE "user" SET protected = 1 WHERE id = (
			SELECT u.id FROM "user" u JOIN "group" g ON instr(',' || u.groups || ',', ',' || g.id || ',')
			WHERE g.protected AND g.display_name = 'Admin'
			ORDER BY u.username != 'admin', u.created_at LIMIT 1)""")

	if "group.perm_change_password" in added:
		# Same as in a new installation
		run('UPDATE "group" SET perm_change_password = 1 WHERE protected')

	if "droplet.restricted_groups" in added:
		# Everyone could use every droplet, now a droplet without groups is for admins only
		run('UPDATE droplet SET restricted_groups = (SELECT group_concat(id) FROM "group")')

	if "droplet.container_persistent_profile_path" in added:  # 0.2.0 only had an on/off switch and used this folder
		run("UPDATE droplet SET container_persistent_profile_path = '/profiles/{droplet_id}/{user_id}' WHERE container_persistent_profile")

	if "droplet_instance.secret" in added:
		# {username} is no longer replaced, so all users would share one profile
		run("""UPDATE droplet SET container_persistent_profile_path = replace(container_persistent_profile_path, '{username}', '{user_name}')""")
		for (name,) in run("SELECT display_name FROM droplet WHERE replace(container_persistent_profile_path, '\\', '/') LIKE '%/%'").fetchall():
			warnings.append(f"Profiles of droplet {name} are now kept in Docker volumes. The old files are still on the host, see \"Upgrading\" in docs/SETUP.md to move them")
		if run("SELECT 1 FROM droplet_instance").first():
			warnings.append("Desktops started before the upgrade can no longer be opened. Destroy them and start new ones")

	return warnings

def upgrade_nginx_config():
	"""
	Docker fills the nginx volume only once, so a new version's default.conf has to be copied there.
	Copies only when the shipped file changed, so an admin's own edits survive restarts.
	"""
	shipped, live = "config/nginx/default.conf", "nginx/default.conf"
	last_shipped = f"{live}.shipped"
	if not os.path.exists(shipped):  # development: the source folder is mounted over the image
		return
	if os.path.exists(last_shipped) and filecmp.cmp(shipped, last_shipped, shallow=False):
		return

	if not (os.path.exists(live) and filecmp.cmp(shipped, live, shallow=False)):
		if os.path.exists(live):
			shutil.copyfile(live, f"{live}.old")
		shutil.copyfile(shipped, live)
		print("Updated nginx/default.conf. The previous one was saved as default.conf.old")
		try:
			from routes.droplet import reload_nginx
			reload_nginx()
		except Exception as e:
			print(f"Could not reload nginx, it will use the new config when it starts: {e}")
	shutil.copyfile(shipped, last_shipped)
