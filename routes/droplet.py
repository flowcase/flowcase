import io
import os
import re
import tarfile
import time
import base64
import json
from typing import Tuple
import docker
import docker.types
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad
from flask import Blueprint, jsonify, request, render_template, redirect, make_response, send_from_directory
from flask_login import login_required, current_user
import psutil
from __init__ import db, __version__
from models.droplet import Droplet, DropletInstance
from models.user import User, Group
from utils.logger import log
from utils.permissions import Permissions, can_access_instance, can_use_droplet
import utils.docker
import utils.settings
import threading

droplet_bp = Blueprint('droplet', __name__)

def public_droplet(droplet):
	# Only return what the dashboard needs
	return {"id": droplet.id, "display_name": droplet.display_name, "description": droplet.description, "image_path": droplet.image_path}

@droplet_bp.route('/api/droplets', methods=['GET'])
@login_required
def get_droplets():
	visible_droplets = sorted((d for d in Droplet.query.all() if can_use_droplet(current_user, d)),
							  key=lambda x: x.display_name)
 
	response = {
		"success": True,
		"droplets": []
	}
 
	for droplet in visible_droplets:
		response["droplets"].append(public_droplet(droplet))
 
	return jsonify(response)

@droplet_bp.route('/api/instances', methods=['GET'])
@login_required
def get_instances():
	instances = DropletInstance.query.filter_by(user_id=current_user.id).all()
 
	response = {
		"success": True,
		"instances": []
	}
 
	for instance in instances:
		droplet = Droplet.query.filter_by(id=instance.droplet_id).first()
		response["instances"].append({"id": instance.id, "droplet": public_droplet(droplet)})
 
	return jsonify(response)

@droplet_bp.route('/api/instance/request', methods=['POST'])
@login_required
def request_new_instance():
	droplet_id = request.json.get('droplet_id')
	droplet = Droplet.query.filter_by(id=droplet_id).first()
	if not droplet:
		return jsonify({"success": False, "error": "Droplet not found"}), 404
		
	if not can_use_droplet(current_user, droplet):
		return jsonify({"success": False, "error": "You don't have access to this droplet"}), 403

	# Check if droplet is a guacamole droplet
	isGuacDroplet: bool = False
	if droplet.droplet_type in ["vnc", "rdp", "ssh"]:
		isGuacDroplet = True

	# Check if docker client is available
	if not utils.docker.docker_client:
		log("ERROR", "Docker client not available")
		return jsonify({"success": False, "error": "Docker service is not available"}), 500

	# Check if docker image is downloaded
	if isGuacDroplet:
		registry, image = None, f"flowcaseweb/flowcase-guac:{__version__}"
	else:
		registry, image = droplet.container_docker_registry, droplet.container_docker_image

	if not utils.docker.check_image_exists(registry, image):
		log("WARNING", f"Docker image {image} not found. Please wait a few minutes and try again.")
		return jsonify({"success": False, "error": "Docker image not found. Image might still be downloading."}), 400

	# Add the row before checking the limits: SQLite allows one writer at a time, so parallel requests count each other
	instance = DropletInstance(droplet_id=droplet_id, user_id=current_user.id)
	db.session.add(instance)
	db.session.flush()

	# Per-user cap so one user cannot use up the host's resources
	max_instances = utils.settings.get("max_instances_per_user")
	if max_instances > 0 and DropletInstance.query.filter_by(user_id=current_user.id).count() > max_instances:
		db.session.delete(instance)
		db.session.commit()
		return jsonify({"success": False, "error": f"You can only have {max_instances} desktops running at once. Close one first."}), 429

	# Check if system has enough resources for this droplet, guacamole droplets do not have resource checks
	if not isGuacDroplet:
		success, error = check_resources(droplet)
		if not success:
			db.session.delete(instance)
			db.session.commit()
			return jsonify({"success": False, "error": error}), 400

	db.session.commit()
 
	# Create a docker container
	log("INFO", f"Creating new instance for user {current_user.username} with droplet {droplet.display_name}")
 
	name = f"flowcase_generated_{instance.id}"
 
	request_resolution = str(request.json.get('resolution') or "")
	if len(request_resolution) < 10 and re.fullmatch(r"[0-9]+x[0-9]+", request_resolution):
		resolution = request_resolution
	else:
		resolution = "1280x720"
  
	# Every step sets the error to show if it fails; the except below cleans up for all of them
	error = "Failed to setup persistent profile volume"
	try:
		# Persistent Profile using Docker volumes
		volume_mount = None
		if droplet.container_persistent_profile_path and not isGuacDroplet:
			# Replace variables for volume name
			volume_name = droplet.container_persistent_profile_path.replace("{user_id}", str(current_user.id))
			volume_name = volume_name.replace("{user_name}", current_user.username)
			volume_name = volume_name.replace("{droplet_id}", str(droplet_id))
			volume_name = volume_name.replace("{droplet_name}", droplet.display_name)
			
			# Create a safe volume name (Docker volume names have restrictions)
			volume_name = re.sub(r'[^a-zA-Z0-9._-]', '_', volume_name)
			volume_name = f"flowcase_profile_{volume_name}"
			
			# Check if volume exists, create if not
			try:
				utils.docker.docker_client.volumes.get(volume_name)
				log("INFO", f"Using existing Docker volume: {volume_name}")
			except docker.errors.NotFound:
				utils.docker.docker_client.volumes.create(name=volume_name)
				log("INFO", f"Created new Docker volume: {volume_name}")
			
			# Mount to user's home directory in container
			volume_mount = docker.types.Mount(
				target="/home/flowcase-user",
				source=volume_name,
				type="volume"
			)
		
		error = "Failed to create container."
		# Guacamole only connects to the server the admin chose, which is usually on the LAN
		network = utils.docker.create_session_network(instance.id, can_block_lan=not isGuacDroplet)
		if not isGuacDroplet and utils.settings.get("block_lan_access"):
			error = "Failed to block LAN access."
			utils.docker.set_lan_block(True)  # the rules are lost if the host's firewall was reset
			error = "Failed to create container."
		
		if not isGuacDroplet:
			container = utils.docker.docker_client.containers.create(
				image=utils.docker.full_image_name(registry, image),
				name=name,
				environment={"DISPLAY": ":1", "VNC_PW": instance.secret, "VNC_RESOLUTION": resolution},
				detach=True,
				network=network,
				mem_limit=f"{droplet.container_memory}000000",
				cpu_shares=int(droplet.container_cores * 1024),
				pids_limit=4096,
				mounts=[volume_mount] if volume_mount else None,
			)
			error = "Failed to copy the desktop viewer from the image."
			save_viewer_files(container, instance.id)
		else: # Guacamole droplet
			container = utils.docker.docker_client.containers.create(
				image=image,
				name=name,
				environment={"GUAC_KEY": instance.secret},
				detach=True,
				network=network,
			)
		
		error = "Failed to connect the container to the droplet's network."
		extra_network = utils.docker.get_network_for_droplet(droplet)
		if extra_network:
			utils.docker.docker_client.networks.get(extra_network).connect(container)
		error = "Failed to start container."
		container.start()
 
		log("INFO", f"Instance created for user {current_user.username} with droplet {droplet.display_name}")
 
		# Wait for the container to start. Must stay below gunicorn's 30 second timeout, which would skip the cleanup
		error = "Failed to verify container status"
		for _ in range(20):
			time.sleep(1)
			container.reload()
			if container.status in ['running', 'exited', 'dead']:
				break
		
		if container.status != 'running':
			error = f"Container failed to start (status: {container.status})"
			raise RuntimeError(f"Container logs: {container.logs().decode('utf-8', 'replace')[-800:]}")
 
		error = "Failed to update nginx configuration"
		write_nginx_config(instance, generate_nginx_config(instance, droplet))
		reload_nginx()
 
	except Exception as e:
		utils.docker.remove_instance_runtime(instance.id)
		db.session.delete(instance)
		db.session.commit()
		log("ERROR", f"{error} (user {current_user.username}): {str(e)}")
		return jsonify({"success": False, "error": error}), 500

	return jsonify({"success": True, "instance_id": instance.id})

def check_resources(droplet: Droplet) -> Tuple[bool, str]:
	"""Expects the new instance's row to be in the session already, so it is part of the totals"""
	instances = DropletInstance.query.all()
		
	# Collect all droplet IDs and fetch droplets in a single query to avoid N+1 problem
	droplet_ids = [instance.droplet_id for instance in instances]
	droplets = Droplet.query.filter(Droplet.id.in_(droplet_ids)).all() if droplet_ids else []
	droplet_dict = {droplet.id: droplet for droplet in droplets}
	
	total_allocated_memory = 0
	total_allocated_cores = 0
	for instance in instances:
		instance_droplet = droplet_dict.get(instance.droplet_id)
		if instance_droplet:
			total_allocated_cores += instance_droplet.container_cores
			total_allocated_memory += instance_droplet.container_memory
	
	# Get system resources
	system_cores = os.cpu_count()
	total_memory = psutil.virtual_memory().total / 1024 / 1024  # Convert to MB
	
	# Apply reasonable safety margins and allow oversubscription for CPU
	# CPU: Allow 2x oversubscription (containers share CPU efficiently via CPU shares)
	# Memory: Use 85% of total memory to leave room for system operations
	max_allowed_memory = total_memory * 0.85
	max_allowed_cores = system_cores * 2.0
	
	if total_allocated_memory > max_allowed_memory:
		log("ERROR", f"Insufficient memory for user {current_user.username} to request droplet {droplet.display_name} - would use {total_allocated_memory}MB of {max_allowed_memory}MB allowed")
		return False, "Insufficient memory to start this droplet"
	
	if total_allocated_cores > max_allowed_cores:
		log("ERROR", f"Insufficient CPU cores for user {current_user.username} to request droplet {droplet.display_name} - would use {total_allocated_cores} of {max_allowed_cores} cores allowed")
		return False, "Insufficient CPU cores to start this droplet"
	
	return True, ""

def generate_nginx_config(instance: DropletInstance, droplet: Droplet) -> str:
	authHeader = base64.b64encode(b'flowcase_user:' + instance.secret.encode()).decode('utf-8')
	container_name = f"flowcase_generated_{instance.id}"
	 
	if droplet.droplet_type == "container":
		nginx_config = open(f"config/nginx/container_template.conf", "r").read()
	else: # Guacamole droplet
		nginx_config = open(f"config/nginx/guac_template.conf", "r").read()

	# Use container name instead of IP as IP address of container droplets will change after docker or system restart
	nginx_config = nginx_config.replace("{container_name}", container_name)
	nginx_config = nginx_config.replace("{authHeader}", authHeader)
	nginx_config = nginx_config.replace("{instance_id}", instance.id)

	return nginx_config

def write_nginx_config(instance: DropletInstance, nginx_config: str):
	with open(f"/flowcase/nginx/containers.d/{instance.id}.conf", "w") as f:
		f.write(nginx_config)

def save_viewer_files(container, instance_id: str):
	"""Copy the viewer pages for nginx to serve. Call before the container starts: users have root inside and could change them"""
	chunks, _ = container.get_archive("/usr/share/kasmvnc/www")
	with tarfile.open(fileobj=io.BytesIO(b"".join(chunks))) as tar:
		# www/Downloads links to the user's home folder, nginx still gets that from the container
		tar.extractall(f"/flowcase/nginx/containers.d/{instance_id}",
			filter=lambda member, path: None if member.name.startswith("www/Downloads") else tarfile.data_filter(member, path))

def reload_nginx():
	nginx_container = utils.docker.docker_client.containers.get("flowcase-nginx")
	result = nginx_container.exec_run("nginx -s reload")
	if result.exit_code != 0:
		log("WARNING", f"Failed to reload Nginx: {result.output.decode()}")

def generate_guac_token(droplet: Droplet, instance: DropletInstance, credentials: dict = None) -> str:
	"""Generate a token for the guacamole instance. `credentials` (username/password typed by the user) override the droplet's."""
	credentials = credentials or {}
	guac_token = {
		"connection": {
			"type": droplet.droplet_type,
			"settings": {
				"hostname": droplet.server_ip,
				"username": credentials.get("username", droplet.server_username),
				"password": credentials.get("password", droplet.server_password),
				"port": droplet.server_port,
				# Keep clipboard bi-directional for Guacamole sessions.
				"disable-copy": "false",
				"disable-paste": "false",
			}
		},
	}

	# RDP servers usually present self-signed certificates, which guacd would otherwise reject
	if droplet.droplet_type == "rdp":
		guac_token["connection"]["settings"]["ignore-cert"] = "true"
		# Let the remote desktop follow the browser window size
		guac_token["connection"]["settings"]["resize-method"] = "display-update"
 
	def encrypt_token(token, key):
		iv = os.urandom(16)  # 16 bytes for AES
		cipher = AES.new(key, AES.MODE_CBC, iv)
  
		# Convert value to JSON and pad it
		padded_data = pad(json.dumps(token).encode(), AES.block_size)

		# Encrypt data
		encrypted_data = cipher.encrypt(padded_data)

		# Encode the IV and encrypted data
		data = {
			'iv': base64.b64encode(iv).decode('utf-8'),
			'value': base64.b64encode(encrypted_data).decode('utf-8')
		}

		# Convert the data dictionary to JSON and then encode it
		json_data = json.dumps(data)
		return base64.b64encode(json_data.encode()).decode('utf-8')

	return encrypt_token(guac_token, instance.secret.encode())
 
@droplet_bp.route('/droplet/<string:instance_id>', methods=['GET'])
@login_required
def droplet(instance_id: str):
	instance = DropletInstance.query.filter_by(id=instance_id).first()
	if not instance:
		return redirect("/")

	if not can_access_instance(current_user, instance):
		return redirect("/")

	try:
		# nginx loses these networks when its container is recreated, for example by an upgrade
		utils.docker.connect_nginx(instance.id)
	except docker.errors.NotFound:
		pass  # started before desktops had their own network
	except Exception as e:
		log("WARNING", f"Could not connect nginx to instance {instance.id}: {str(e)}")

	using_guac = False
	guac_token = None
	droplet = Droplet.query.filter_by(id=instance.droplet_id).first()
	if droplet.droplet_type in ["vnc", "rdp", "ssh"]:
		using_guac = True
		if not instance.secret:  # created before per-instance secrets; recreate it
			return redirect("/")
		guac_token = generate_guac_token(droplet, instance)

	return render_template('droplet.html', instance_id=instance_id, droplet=droplet, guacamole=using_guac, guac_token=guac_token)

@droplet_bp.route('/api/instance/<string:instance_id>/viewing', methods=['POST'])
@login_required
def viewing_instance(instance_id: str):
	instance = DropletInstance.query.filter_by(id=instance_id).first()
	if not instance or not can_access_instance(current_user, instance):
		return jsonify({"success": False, "error": "Instance not found"}), 404

	return jsonify({"success": True})

@droplet_bp.route('/api/instance/<string:instance_id>/guac_token', methods=['POST'])
@login_required
def new_guac_token(instance_id: str):
	"""Build a fresh connection token using a username/password entered by the user"""
	instance = DropletInstance.query.filter_by(id=instance_id).first()
	if not instance or not can_access_instance(current_user, instance):
		return jsonify({"success": False, "error": "Instance not found"}), 404

	droplet = Droplet.query.filter_by(id=instance.droplet_id).first()
	if droplet.droplet_type not in ["vnc", "rdp", "ssh"] or not instance.secret:
		return jsonify({"success": False, "error": "This instance does not use a remote login"}), 400

	data = request.get_json(silent=True) or {}
	credentials = {key: data[key] for key in ("username", "password") if isinstance(data.get(key), str)}

	return jsonify({"success": True, "token": generate_guac_token(droplet, instance, credentials)})

@droplet_bp.route('/api/instance/<string:instance_id>/destroy', methods=['POST'])
@login_required
def stop_instance(instance_id: str):
	instance = DropletInstance.query.filter_by(id=instance_id).first()
	if not instance:
		return jsonify({"success": False, "error": "Instance not found"}), 404

	if not can_access_instance(current_user, instance) and not current_user.has_permission(Permissions.EDIT_INSTANCES):
		return jsonify({"success": False, "error": "Unauthorized"}), 403

	utils.docker.remove_instance_runtime(instance.id)
	db.session.delete(instance)
	db.session.commit()
 
	return jsonify({"success": True})