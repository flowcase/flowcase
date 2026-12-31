import platform
import sys
import os
import threading
from flask import Blueprint, current_app, jsonify, request
from flask_login import login_required, current_user
from sqlalchemy.sql import func
from __init__ import db, bcrypt, __version__
from models.user import User, Group
from models.droplet import Droplet, DropletInstance
from models.registry import Registry
from models.log import Log
from utils.permissions import Permissions, can_grant, group_permissions
from utils.logger import log
import utils.docker
import utils.settings
import requests

admin_bp = Blueprint('admin', __name__)

def fetch_registry(url):
	try:
		info = requests.get(f"{url}/info.json", timeout=5)
		info.raise_for_status()
		droplets = requests.get(f"{url}/droplets.json", timeout=5)
		droplets.raise_for_status()
		info, droplets = info.json(), droplets.json()
		if not isinstance(info, dict) or not isinstance(droplets, list):
			raise ValueError("info.json must be an object and droplets.json a list")
		# The Registry tab needs at least one tag to offer. One bad entry must not hide the rest
		usable = [d for d in droplets if isinstance(d, dict) and isinstance(d.get("container_docker_tags"), list) and d["container_docker_tags"]]
		if len(usable) < len(droplets):
			log("WARNING", f"Skipped {len(droplets) - len(usable)} droplets without container_docker_tags in registry {url}")
		return info, usable
	except Exception as e:
		log("ERROR", f"Failed to get registry info from {url}: {e}")
		return {"name": "Failed to get info"}, []

def pull_in_background(pull, *args):
	"""Run an image pull after the response is sent: gunicorn kills a request after 30 seconds. The result goes to the log."""
	app = current_app._get_current_object()

	def run():
		with app.app_context():
			pull(*args)

	threading.Thread(target=run, daemon=True).start()

def get_container_ip(container, droplet):
	"""Get the IP address of a container, prioritizing the network nginx uses"""
	networks = container.attrs['NetworkSettings']['Networks']
	
	# The instance's own network has the container's name. Older desktops are on the default network
	for network_name in [container.name, 'flowcase_default_network']:
		if network_name in networks and networks[network_name]['IPAddress']:
			return networks[network_name]['IPAddress']
	
	# If not found, check the droplet's specified network
	if droplet.container_network and droplet.container_network in networks:
		return networks[droplet.container_network]['IPAddress']
	
	# Fall back to other networks
	for network_name in ['default_network', 'bridge']:
		if network_name in networks and networks[network_name]['IPAddress']:
			return networks[network_name]['IPAddress']
	
	return "N/A"

@admin_bp.route('/system_info', methods=['GET'])
@login_required
def api_admin_system():
	if not Permissions.check_permission(current_user.id, Permissions.ADMIN_PANEL):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	#Get Nginx version
	nginx_version = None
	try:
		#get docker container
		nginx_container = utils.docker.docker_client.containers.get("flowcase-nginx")
		result = nginx_container.exec_run("nginx -v")
		nginx_version = result.output.decode('utf-8').split("\n")[0].replace("nginx version: nginx/", "")
	except:
		nginx_version = "Unable to get version"

	response = {
		"success": True,
		"system": {
			"hostname": os.popen("hostname").read().strip(),
			"os": f"{platform.system()} {platform.release()}"
		},
		"version": {
			"flowcase": __version__,
			"python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
			"docker": utils.docker.get_docker_version(),
			"nginx": nginx_version,
		},
	}
 
	return jsonify(response)

@admin_bp.route('/users', methods=['GET'])
@login_required
def api_admin_users():
	if not Permissions.check_permission(current_user.id, Permissions.VIEW_USERS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403
	
	users = User.query.all()
 
	response = {
		"success": True,
		"users": []
	}
 
	for user in users:
		response["users"].append({
			"id": user.id,
			"username": user.username,
			"created_at": user.created_at,
			"usertype": user.usertype,
			"protected": user.protected,
			"force_password_reset": user.force_password_reset,
			"groups": []
		})
		
		user_groups = user.groups.split(",")
		groups = Group.query.all()
		for group in groups:
			if group.id in user_groups:
				response["users"][-1]["groups"].append({
					"id": group.id,
					"display_name": group.display_name
				})
 
	return jsonify(response)

@admin_bp.route('/instances', methods=['GET'])
@login_required
def api_admin_instances():
	if not Permissions.check_permission(current_user.id, Permissions.VIEW_INSTANCES):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	if not utils.docker.is_docker_available():
		return jsonify({
			"success": False, 
			"error": "Docker service is not available, can't retrieve instances"
		}), 503

	instances = DropletInstance.query.all()
 
	response = {
		"success": True,
		"instances": []
	}
 
	for instance in instances:
		try:
			droplet = Droplet.query.filter_by(id=instance.droplet_id).first()
			user = User.query.filter_by(id=instance.user_id).first()
			container = utils.docker.docker_client.containers.get(f"flowcase_generated_{instance.id}")
			response["instances"].append({
				"id": instance.id,
				"created_at": instance.created_at,
				"updated_at": instance.updated_at,
				"ip": get_container_ip(container, droplet),
				"droplet": {
					"id": droplet.id,
					"display_name": droplet.display_name,
					"description": droplet.description,
					"container_docker_image": droplet.container_docker_image,
					"container_docker_registry": droplet.container_docker_registry,
					"container_cores": droplet.container_cores,
					"container_memory": droplet.container_memory,
					"container_network": droplet.container_network,
					"image_path": droplet.image_path
				},
				"user": {
					"id": user.id,
					"username": user.username
				}
			})
		except Exception as e:
			# Skip this instance if we can't get container info
			continue
 
	return jsonify(response)

@admin_bp.route('/droplets', methods=['GET'])
@login_required
def api_admin_droplets():
	if not Permissions.check_permission(current_user.id, Permissions.VIEW_DROPLETS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	droplets = Droplet.query.all()
	droplets = sorted(droplets, key=lambda x: x.display_name)
 
	response = {
		"success": True,
		"droplets": []
	}
 
	for droplet in droplets:
		response["droplets"].append({
			"id": droplet.id,
			"display_name": droplet.display_name,
			"description": droplet.description,
			"image_path": droplet.image_path,
			"droplet_type": droplet.droplet_type,
			"container_docker_image": droplet.container_docker_image,
			"container_docker_registry": droplet.container_docker_registry,
			"container_cores": droplet.container_cores,
			"container_memory": droplet.container_memory,
			"container_persistent_profile_path": droplet.container_persistent_profile_path,
			"container_network": droplet.container_network,
			"server_ip": droplet.server_ip,
			"server_port": droplet.server_port,
			"server_username": droplet.server_username,
			"server_password": "********************************" if droplet.server_password else None,
			"restricted_groups": droplet.restricted_groups
		})
 
	return jsonify(response)

@admin_bp.route('/droplet', methods=['POST'])
@login_required
def api_admin_edit_droplet():
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_DROPLETS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	droplet_id = request.json.get('id')
	droplet = Droplet.query.filter_by(id=droplet_id).first()
 
	create_new = False
	if not droplet or droplet_id == "null":
		create_new = True
		droplet = Droplet()
  
	# Validate input
	droplet.description = request.json.get('description', None)
	if droplet.description == "":
		droplet.description = None
	droplet.image_path = request.json.get('image_path', None)
	if droplet.image_path == "":
		droplet.image_path = None
		
	# Handle restricted groups
	restricted_groups = request.json.get('restricted_groups', [])
	if restricted_groups:
		droplet.restricted_groups = ','.join(restricted_groups)
	else:
		droplet.restricted_groups = None

	droplet.display_name = request.json.get('display_name')
	if not droplet.display_name:
		return jsonify({"success": False, "error": "Display Name is required"}), 400

	droplet.droplet_type = request.json.get('droplet_type')
	if not droplet.droplet_type:
		return jsonify({"success": False, "error": "Droplet Type is required"}), 400
 
	if droplet.droplet_type == "container":
		droplet.container_docker_registry = request.json.get('container_docker_registry')
		if not droplet.container_docker_registry:
			return jsonify({"success": False, "error": "Docker Registry is required"}), 400

		droplet.container_docker_image = request.json.get('container_docker_image')
		if not droplet.container_docker_image:
			return jsonify({"success": False, "error": "Docker Image is required"}), 400
	
		# Ensure cores and memory are integers
		if not request.json.get('container_cores'):
			return jsonify({"success": False, "error": "Cores is required"}), 400
		if not request.json.get('container_memory'):
			return jsonify({"success": False, "error": "Memory is required"}), 400

		try:
			droplet.container_cores = float(request.json.get('container_cores'))
		except:
			return jsonify({"success": False, "error": "Cores must be a number"}), 400
		try:
			droplet.container_memory = float(request.json.get('container_memory'))
		except:
			return jsonify({"success": False, "error": "Memory must be a number"}), 400

		# Check if cores or memory are negative
		if droplet.container_cores < 0:
			return jsonify({"success": False, "error": "Cores cannot be negative"}), 400
		if droplet.container_memory < 0:
			return jsonify({"success": False, "error": "Memory cannot be negative"}), 400

		droplet.container_persistent_profile_path = request.json.get('container_persistent_profile_path')
		if not droplet.container_persistent_profile_path:
			droplet.container_persistent_profile_path = None
			
		droplet.container_network = request.json.get('container_network')
		if not droplet.container_network:
			droplet.container_network = None
  
	elif droplet.droplet_type == "vnc" or droplet.droplet_type == "rdp" or droplet.droplet_type == "ssh":
		droplet.server_ip = request.json.get('server_ip')
		if not droplet.server_ip:
			return jsonify({"success": False, "error": "Server IP is required"}), 400

		droplet.server_port = request.json.get('server_port')
		if not droplet.server_port:
			return jsonify({"success": False, "error": "Server Port is required"}), 400
  
		droplet.server_username = request.json.get('server_username', None)
		if droplet.server_username == "":
			droplet.server_username = None
   
		new_server_password = request.json.get('server_password', None)
		if new_server_password != "********************************":
			droplet.server_password = new_server_password
  
		droplet.container_cores = 1
		droplet.container_memory = 1024
  
	if create_new:
		db.session.add(droplet)
 
	db.session.commit()
 
	return jsonify({
		"success": True,
		"droplet_id": droplet.id
	})

@admin_bp.route('/droplet', methods=['DELETE'])
@login_required
def api_admin_delete_droplet():
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_DROPLETS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403
	
	droplet_id = request.json.get('id')
	droplet = Droplet.query.filter_by(id=droplet_id).first()
	if not droplet:
		return jsonify({"success": False, "error": "Droplet not found"}), 404
 
	# Delete the instances first: an instance without its droplet breaks its owner's dashboard
	for instance in DropletInstance.query.filter_by(droplet_id=droplet_id).all():
		utils.docker.remove_instance_runtime(instance.id)
		db.session.delete(instance)
		db.session.commit()

	db.session.delete(droplet)
	db.session.commit()
 
	return jsonify({"success": True})

@admin_bp.route('/instance', methods=['DELETE'])
@login_required
def api_admin_delete_instance():
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_INSTANCES):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	instance_id = request.json.get('id')
	instance = DropletInstance.query.filter_by(id=instance_id).first()
	if not instance:
		return jsonify({"success": False, "error": "Instance not found"}), 404
 
	utils.docker.remove_instance_runtime(instance.id)
	db.session.delete(instance)
	db.session.commit()
 
	return jsonify({"success": True})

@admin_bp.route('/user', methods=['POST'])
@login_required
def api_admin_edit_user():
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_USERS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	user_id = request.json.get('id')
	user = User.query.filter_by(id=user_id).first()
 
	create_new = False
	if not user or user_id == "null":
		create_new = True
		user = User()
  
	# Validate input
	username = request.json.get('username')
	if not username:
		return jsonify({"success": False, "error": "Username is required"}), 400
	if " " in username:
		return jsonify({"success": False, "error": "Username cannot contain spaces"}), 400
	
	# Convert username to lowercase for case-insensitive handling
	username = username.lower()
	requested_groups = [str(group) for group in request.json.get('groups') or []]

	# Protected users keep their name and stay in the Admin group
	if not create_new and user.protected:
		if username != user.username:
			return jsonify({"success": False, "error": "Cannot change username of protected user"}), 400
		admin_group = Group.query.filter_by(display_name="Admin", protected=True).first()
		if admin_group and admin_group.id not in requested_groups:
			requested_groups.append(admin_group.id)

	groups = ','.join(requested_groups)
	if not groups:
		return jsonify({"success": False, "error": "Groups are required"}), 400

	# Checked before the user is changed. The joined string is split again, so an id containing a comma cannot hide a second group
	affected_groups = groups.split(',')
	if not create_new:
		affected_groups += user.get_groups()
	if not can_grant(current_user, group_permissions(affected_groups)):
		return jsonify({"success": False, "error": "You cannot give or edit access that you do not have yourself"}), 403

	existing = User.query.filter_by(username=username).first()
	if existing and existing is not user:
		return jsonify({"success": False, "error": "A user with this username already exists"}), 400

	user.username = username
	user.groups = groups
	user.force_password_reset = user.usertype != "External" and bool(request.json.get('force_password_reset'))

	# Passwords can only be set here; users change their own through /account/password
	if create_new:
		from routes.auth import generate_auth_token, password_error
		error = password_error(request.json.get('password'))
		if error:
			return jsonify({"success": False, "error": error}), 400
		user.password = bcrypt.generate_password_hash(request.json.get('password')).decode('utf-8')
		user.auth_token = generate_auth_token()
 
	if create_new:
		db.session.add(user)
 
	db.session.commit()
 
	return jsonify({"success": True})

@admin_bp.route('/user', methods=['DELETE'])
@login_required
def api_admin_delete_user():
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_USERS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	user_id = request.json.get('id')
	user = User.query.filter_by(id=user_id).first()
	if not user:
		return jsonify({"success": False, "error": "User not found"}), 404
	
	if user.protected:
		return jsonify({"success": False, "error": "This user is protected. Protected users cannot be deleted."}), 400

	if not can_grant(current_user, group_permissions(user.get_groups())):
		return jsonify({"success": False, "error": "You cannot delete a user with access that you do not have yourself"}), 403

	# Delete the instances first, so none is left without an owner if this is interrupted
	for instance in DropletInstance.query.filter_by(user_id=user_id).all():
		utils.docker.remove_instance_runtime(instance.id)
		db.session.delete(instance)
		db.session.commit()

	db.session.delete(user)
	db.session.commit()
 
	return jsonify({"success": True})

@admin_bp.route('/groups', methods=['GET'])
@login_required
def api_admin_groups():
	view_groups = Permissions.check_permission(current_user.id, Permissions.VIEW_GROUPS)
	if not (view_groups or current_user.has_permission(Permissions.VIEW_DROPLETS) or current_user.has_permission(Permissions.VIEW_USERS)):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	groups = Group.query.all()
 
	response = {
		"success": True,
		"groups": []
	}
 
	for group in groups:
		response["groups"].append({
			"id": group.id,
			"display_name": group.display_name,
			"protected": group.protected,
			"permissions": {
				"admin_panel": group.perm_admin_panel,
				"view_instances": group.perm_view_instances,
				"edit_instances": group.perm_edit_instances,
				"view_users": group.perm_view_users,
				"edit_users": group.perm_edit_users,
				"view_droplets": group.perm_view_droplets,
				"edit_droplets": group.perm_edit_droplets,
				"view_registry": group.perm_view_registry,
				"edit_registry": group.perm_edit_registry,
				"view_groups": group.perm_view_groups,
				"edit_groups": group.perm_edit_groups,
				"change_password": group.perm_change_password
			} if view_groups else None
		})
 
	return jsonify(response)

@admin_bp.route('/group', methods=['POST'])
@login_required
def api_admin_edit_group():
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_GROUPS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	group_id = request.json.get('id')
	group = Group.query.filter_by(id=group_id).first()
 
	create_new = False
	if not group or group_id == "null":
		create_new = True
		group = Group()
		group.protected = False
	
	# Validate input
	new_display_name = request.json.get('display_name')
	if not new_display_name:
		return jsonify({"success": False, "error": "Display Name is required"}), 400

	if not can_grant(current_user, group_permissions([group.id])):
		return jsonify({"success": False, "error": "You cannot edit a group with permissions that you do not have yourself"}), 403

	# Only what was sent changes, so a caller that does not know a permission cannot remove it
	names = [column.name for column in Group.__table__.columns if column.name.startswith('perm_')]
	permissions = {name: bool(request.json[name]) for name in names if name in request.json}
	if group.protected and group.display_name == "Admin":
		if not all(permissions.values()):
			return jsonify({"success": False, "error": "The Admin group always has every permission"}), 400
		# Saving also gives back any permission the group has lost
		permissions = dict.fromkeys(names, True)
	elif not can_grant(current_user, {name for name, value in permissions.items() if value}):
		return jsonify({"success": False, "error": "You cannot give a permission that you do not have yourself"}), 403

	# Check if this is a protected group and the display name is being changed
	if not create_new and group.protected and group.display_name != new_display_name:
		return jsonify({"success": False, "error": "Cannot change display name of protected group"}), 400
		
	group.display_name = new_display_name
 
	for name in names:
		setattr(group, name, permissions.get(name, bool(getattr(group, name))))
 
	if create_new:
		db.session.add(group)
 
	db.session.commit()
 
	return jsonify({"success": True})

@admin_bp.route('/group', methods=['DELETE'])
@login_required
def api_admin_delete_group():
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_GROUPS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	group_id = request.json.get('id')
	group = Group.query.filter_by(id=group_id).first()
	if not group:
		return jsonify({"success": False, "error": "Group not found."}), 404
 
	if group.protected:
		return jsonify({"success": False, "error": "This group is protected. Protected groups cannot be deleted."}), 400

	if not can_grant(current_user, group_permissions([group.id])):
		return jsonify({"success": False, "error": "You cannot delete a group with permissions that you do not have yourself"}), 403

	db.session.delete(group)
	db.session.commit()
 
	return jsonify({"success": True})

@admin_bp.route('/registry')
@login_required
def api_admin_registry():
	if not Permissions.check_permission(current_user.id, Permissions.VIEW_REGISTRY):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	import os
	registry_lock = os.environ.get('FLOWCASE_REGISTRY_LOCK')

	response = {
		"success": True,
		"flowcase_version": __version__,
		"registry": [],
		"registry_locked": bool(registry_lock)
	}

	if registry_lock:
		# Return the locked registry from environment variable
		info, droplets = fetch_registry(registry_lock)
		response["registry"].append({
			"id": "locked",
			"url": registry_lock,
			"info": info,
			"droplets": droplets
		})
	else:
		# Return registries from database
		registry = Registry.query.all()
		for r in registry:
			# Get info
			info, droplets = fetch_registry(r.url)

			response["registry"].append({
				"id": r.id,
				"url": r.url,
				"info": info,
				"droplets": droplets
			})

	return jsonify(response)

@admin_bp.route('/registry', methods=['POST', 'DELETE'])
@login_required
def api_admin_edit_registry():
	import os
	registry_lock = os.environ.get('FLOWCASE_REGISTRY_LOCK')
	
	# Block all registry editing when locked
	if registry_lock:
		return jsonify({"success": False, "error": "Registry is locked and cannot be modified"}), 403
	
	if request.method == 'POST':
		if not Permissions.check_permission(current_user.id, Permissions.EDIT_REGISTRY):
			return jsonify({"success": False, "error": "Unauthorized"}), 403

		url = request.json.get('url')
		if not url:
			return jsonify({"success": False, "error": "URL is required"}), 400

		# Check if registry already exists
		registry = Registry.query.filter_by(url=url).first()
		if registry:
			return jsonify({"success": False, "error": "Registry with this URL already exists"}), 400
	
		registry = Registry(url=url)
		db.session.add(registry)
		db.session.commit()
	
		return jsonify({"success": True})

	elif request.method == 'DELETE':
		if not Permissions.check_permission(current_user.id, Permissions.EDIT_REGISTRY):
			return jsonify({"success": False, "error": "Unauthorized"}), 403

		registry_id = request.json.get('id')
		registry = Registry.query.filter_by(id=registry_id).first()
		if not registry:
			return jsonify({"success": False, "error": "Registry not found"}), 404
	
		db.session.delete(registry)
		db.session.commit()
 
		return jsonify({"success": True})

@admin_bp.route('/logs', methods=['GET'])
@login_required
def api_admin_logs():
	if not current_user.has_permission(Permissions.ADMIN_PANEL):
		return jsonify({"success": False, "error": "You do not have permission to view logs"})
	
	page = request.args.get('page', 1, type=int)
	per_page = request.args.get('per_page', 50, type=int)
	log_type = request.args.get('type', None)
	
	query = Log.query
	
	if log_type and log_type.upper() in ['DEBUG', 'INFO', 'WARNING', 'ERROR']:
		query = query.filter(Log.level == log_type.upper())
	
	logs_pagination = query.order_by(Log.created_at.desc()).paginate(page=page, per_page=per_page, error_out=False)
	logs = logs_pagination.items
	
	return jsonify({
		"success": True,
		"logs": [
			{
				"id": log.id,
				"created_at": log.created_at.strftime('%Y-%m-%d %H:%M:%S'),
				"level": log.level,
				"message": log.message
			} for log in logs
		],
		"pagination": {
			"page": page,
			"per_page": per_page,
			"total": logs_pagination.total,
			"pages": logs_pagination.pages
		}
	}) 

@admin_bp.route('/images/status', methods=['GET'])
@login_required
def api_admin_images_status():
	"""Get the download status of all droplet images"""
	if not Permissions.check_permission(current_user.id, Permissions.VIEW_DROPLETS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	if not utils.docker.is_docker_available():
		return jsonify({
			"success": False, 
			"error": "Docker service is not available"
		}), 503

	status = utils.docker.get_images_status()
	
	return jsonify({
		"success": True,
		"images": status
	})

@admin_bp.route('/images/pull', methods=['POST'])
@login_required
def api_admin_pull_image():
	"""Pull a specific droplet image"""
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_DROPLETS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	if not utils.docker.is_docker_available():
		return jsonify({
			"success": False, 
			"error": "Docker service is not available"
		}), 503

	droplet_id = request.json.get('droplet_id')
	registry = request.json.get('registry')
	image = request.json.get('image')
	
	# Handle auto-download case where registry and image are provided directly
	if registry and image:
		image_name = image

	# Handle droplet_id case (existing functionality)
	elif not droplet_id:
		return jsonify({"success": False, "error": "Droplet ID is required"}), 400

	# Handle special guac droplet
	elif droplet_id == "guac":
		from __init__ import __version__
		registry = "https://index.docker.io/v1/"
		image_name = f"flowcaseweb/flowcase-guac:{__version__}"
	else:
		# Get droplet info
		droplet = Droplet.query.filter_by(id=droplet_id).first()
		if not droplet:
			return jsonify({"success": False, "error": "Droplet not found"}), 404

		if not droplet.container_docker_image:
			return jsonify({"success": False, "error": "Droplet has no Docker image configured"}), 400

		registry = droplet.container_docker_registry
		image_name = droplet.container_docker_image

	pull_in_background(utils.docker.pull_single_image, registry, image_name)

	return jsonify({
		"success": True,
		"message": f"Started downloading {image_name}. Refresh the status or check the logs for progress."
	})

@admin_bp.route('/images/pull-all', methods=['POST'])
@login_required
def api_admin_pull_all_images():
	"""Pull all droplet images"""
	if not Permissions.check_permission(current_user.id, Permissions.EDIT_DROPLETS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	if not utils.docker.is_docker_available():
		return jsonify({
			"success": False, 
			"error": "Docker service is not available"
		}), 503

	try:
		pull_in_background(utils.docker.pull_images)
		
		return jsonify({
			"success": True,
			"message": "Started downloading all images. Check logs for progress."
		})
	except Exception as e:
		return jsonify({
			"success": False,
			"error": "Failed to start image downloads."
		}), 500 

@admin_bp.route('/images/logs', methods=['GET'])
@login_required
def api_admin_image_logs():
	"""Get recent image download logs and errors"""
	if not Permissions.check_permission(current_user.id, Permissions.VIEW_DROPLETS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	try:
		page = request.args.get('page', 1, type=int)
		per_page = request.args.get('per_page', 50, type=int)
		log_type = request.args.get('type', None)
		
		# Build query for logs related to Docker image operations
		query = Log.query.filter(Log.message.like('%Docker image%'))
		
		# Apply log level filter if specified
		if log_type and log_type.upper() in ['DEBUG', 'INFO', 'WARNING', 'ERROR']:
			query = query.filter(Log.level == log_type.upper())
		
		# Get paginated results
		logs_pagination = query.order_by(Log.created_at.desc()).paginate(
			page=page, per_page=per_page, error_out=False
		)
		logs = logs_pagination.items
		
		# Format logs for response
		formatted_logs = []
		for log in logs:
			formatted_logs.append({
				"id": log.id,
				"created_at": log.created_at.strftime('%Y-%m-%d %H:%M:%S'),
				"level": log.level,
				"message": log.message
			})
		
		return jsonify({
			"success": True,
			"logs": formatted_logs,
			"pagination": {
				"page": page,
				"per_page": per_page,
				"total": logs_pagination.total,
				"pages": logs_pagination.pages
			}
		})
		
	except Exception as e:
		return jsonify({
			"success": False,
			"error": "Failed to fetch image logs."
		}), 500

@admin_bp.route('/networks', methods=['GET'])
@login_required
def api_admin_networks():
	"""Get list of available Docker networks"""
	if not Permissions.check_permission(current_user.id, Permissions.VIEW_DROPLETS):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	if not utils.docker.is_docker_available():
		return jsonify({
			"success": False,
			"error": "Docker service is not available"
		}), 503
	
	try:
		all_networks = utils.docker.list_available_networks()
		
		# Filter networks: only include networks starting with lan_ or vlan_
		filtered_networks = []
		for network in all_networks:
			network_name = network["name"]
			if network_name.startswith(("lan_", "vlan_")):
				filtered_networks.append(network)
		
		return jsonify({
			"success": True,
			"networks": filtered_networks
		})
	except Exception as e:
		log("ERROR", f"Error listing networks: {str(e)}")
		return jsonify({"success": False, "error": "Failed to list networks."}), 500

def _can_manage_settings():
	return (Permissions.check_permission(current_user.id, Permissions.ADMIN_PANEL)
		and Permissions.check_permission(current_user.id, Permissions.EDIT_GROUPS))

@admin_bp.route('/settings', methods=['GET'])
@login_required
def api_admin_settings():
	if not _can_manage_settings():
		return jsonify({"success": False, "error": "Unauthorized"}), 403
	return jsonify({"success": True, "settings": utils.settings.get_all()})

@admin_bp.route('/settings', methods=['POST'])
@login_required
def api_admin_edit_settings():
	if not _can_manage_settings():
		return jsonify({"success": False, "error": "Unauthorized"}), 403
	values = request.get_json(silent=True)
	if not isinstance(values, dict):
		return jsonify({"success": False, "error": "Invalid request"}), 400
	clean, error = utils.settings.validate(values)
	if error:
		return jsonify({"success": False, "error": error}), 400
	before = utils.settings.get_all()
	block_lan = clean.get("block_lan_access", before["block_lan_access"])
	if block_lan != before["block_lan_access"]:
		try:
			utils.docker.set_lan_block(block_lan)
		except Exception as e:
			log("ERROR", f"Failed to change the LAN firewall rules: {str(e)}")
			return jsonify({"success": False, "error": "Failed to change the LAN firewall rules. No settings were saved. See the logs for details."}), 500
	utils.settings.save(clean)
	changes = [f"{key}: {before[key]} -> {value}" for key, value in clean.items() if before[key] != value]
	if changes:
		log("INFO", f"{current_user.username} changed settings: {'; '.join(changes)}")
	return jsonify({"success": True, "settings": utils.settings.get_all()})
