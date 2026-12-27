import re
import os
import shutil
import threading
import docker
from utils.logger import log
from __init__ import __version__

docker_client = None

def init_docker():
	global docker_client
	
	if docker_client is not None:
		return docker_client
		
	try:
		docker_client = docker.DockerClient(base_url=os.getenv("DOCKER_HOST"))
		docker_client.ping()

		ensure_default_network()

		return docker_client
		
	except Exception as e:
		print(f"Docker connection failed: {str(e)}")
		docker_client = None
		return None

def is_docker_available():
	"""Return True if the Docker client is initialized and working"""
	return docker_client is not None

def get_docker_version():
	"""Return Docker version or error message if not available"""
	if not docker_client:
		return "Docker not available"
	
	try:
		return docker_client.version()["Version"]
	except Exception as e:
		return f"Error: {str(e)}"

def cleanup_containers(app=None):
	"""Clean up orphaned containers and restart existing ones"""
	if not docker_client:
		print("No Docker client available, skipping container cleanup")
		return
		
	try:
		# Import here to avoid circular imports
		from models.droplet import DropletInstance
		
		print("Starting container cleanup and persistence check")
		
		# Get all instance IDs from the database - handle application context
		instance_ids = []
		if app:
			with app.app_context():
				instances = DropletInstance.query.all()
				instance_ids = [instance.id for instance in instances]
				print(f"Found {len(instance_ids)} active droplet instances in database")
		else:
			# When called without app context, just clean up orphaned containers
			# based on naming pattern without checking database
			print("No application context provided, skipping instance persistence check")
		
		# Get all containers
		containers = docker_client.containers.list(all=True)
		flowcase_containers = 0
		orphaned_containers = 0
		restarted_containers = 0
		kept_ids = set()
		
		for container in containers:
			regex = re.compile(r"flowcase_generated_([a-z0-9]+(-[a-z0-9]+)+)", re.IGNORECASE)
			match = regex.match(container.name)
			if match:
				flowcase_containers += 1
				# Extract instance ID from container name
				container_instance_id = container.name.replace("flowcase_generated_", "")
				
				if app:
					# If container doesn't have a corresponding instance in the database, remove it
					if container_instance_id not in instance_ids:
						orphaned_containers += 1
						print(f"Removing orphaned container {container.name} (status: {container.status})")
						try:
							container.stop()
							container.remove()
						except Exception as e:
							print(f"Error removing container {container.name}: {str(e)}")
					else:
						kept_ids.add(container_instance_id)
						# If container is stopped, restart it
						if container.status != "running":
							restarted_containers += 1
							print(f"Restarting container {container.name} (status: {container.status})")
							try:
								container.restart()
							except Exception as e:
								print(f"Error restarting container {container.name}: {str(e)}")
				else:
					# Without app context, we can't check database, so just keep all containers
					# If container is stopped, restart it
					if container.status != "running":
						restarted_containers += 1
						print(f"Restarting container {container.name} (status: {container.status})")
						try:
							container.restart()
						except Exception as e:
							print(f"Error restarting container {container.name}: {str(e)}")
		
		# Drop instances whose container is gone, and nginx files without a live instance
		if app:
			from __init__ import db
			with app.app_context():
				for instance in DropletInstance.query.all():
					if instance.id not in kept_ids:
						print(f"Removing instance {instance.id}: its container no longer exists")
						db.session.delete(instance)
				db.session.commit()
			conf_dir = "/flowcase/nginx/containers.d"
			if os.path.isdir(conf_dir):
				for name in os.listdir(conf_dir):
					if name != ".gitkeep" and name.removesuffix(".conf") not in kept_ids:
						print(f"Removing stale nginx files {name}")
						path = os.path.join(conf_dir, name)
						shutil.rmtree(path) if os.path.isdir(path) else os.remove(path)

		print(f"Container cleanup complete: {flowcase_containers} flowcase containers found, {orphaned_containers} orphaned containers removed, {restarted_containers} containers restarted")
							
	except Exception as e:
		print(f"Error in container cleanup: {str(e)}")

def remove_instance_runtime(instance_id):
	"""Remove an instance's container, nginx config and viewer files. Does not touch the database row."""
	if docker_client:
		try:
			container = docker_client.containers.get(f"flowcase_generated_{instance_id}")
			container.remove(force=True)
			# In a thread, because deleting a large image could outlast gunicorn's 30 second timeout
			threading.Thread(target=remove_replaced_image, args=(container.attrs["Config"]["Image"], container.attrs["Image"]), daemon=True).start()
		except docker.errors.NotFound:
			pass
		except Exception as e:
			log("ERROR", f"Error removing container for instance {instance_id}: {str(e)}")
	try:
		conf = f"/flowcase/nginx/containers.d/{instance_id}.conf"
		if os.path.exists(conf):
			os.remove(conf)
		viewer = conf.removesuffix(".conf")
		if os.path.exists(viewer):
			shutil.rmtree(viewer)
	except Exception as e:
		log("ERROR", f"Error removing nginx files for instance {instance_id}: {str(e)}")

def full_image_name(registry, image):
	"""The name Docker uses for a droplet's image; a missing tag means latest, as in docker pull"""
	name = image if not registry or "docker.io" in registry else f"{registry.rstrip('/')}/{image}"
	# A colon before the last slash is a registry port, not a tag
	return name if ":" in name.rsplit("/", 1)[-1] else f"{name}:latest"

def remove_replaced_image(image_name, old_id):
	"""Delete an old version of an image once its name points to a newer one. Called after a pull and after a desktop closes."""
	try:
		if docker_client.images.get(image_name).id == old_id or docker_client.images.get(old_id).tags:
			return
		# Without force, Docker refuses while any container still uses the image
		docker_client.images.remove(old_id)
		print(f"Removed old version of Docker image {image_name}")
	except docker.errors.ImageNotFound:
		pass
	except Exception as e:
		if getattr(e, "status_code", None) != 409:
			print(f"Error removing old version of Docker image {image_name}: {e}")

def pull_images(failing=None):
	"""
	Pull all required docker images for Flowcase. Only downloads, new versions and failures are logged.
	The background loop passes the same set every time, so an image that keeps failing is logged once.
	"""
	manual = failing is None
	if manual:
		failing = set()
	if not docker_client:
		print("No Docker client available, skipping image pull")
		return
		
	from models.droplet import Droplet
	
	try:
		# Define all required images for Flowcase
		required_images = [
			# Guacamole image (always required)
			{
				"name": f"flowcaseweb/flowcase-guac:{__version__}",
				"description": "Guacamole VNC Server"
			}
		]
		
		# Add droplet images from database
		droplets = Droplet.query.all()
		for droplet in droplets:
			if droplet.container_docker_image is None:
				continue
				
			image = full_image_name(droplet.container_docker_registry, droplet.container_docker_image)
			required_images.append({
				"name": image,
				"description": f"Droplet: {droplet.display_name}"
			})

		# Pull all required images
		for img_info in required_images:
			image_name = img_info["name"]
			description = img_info["description"]
			
			try:
				try:
					old_id = docker_client.images.get(image_name).id
				except docker.errors.ImageNotFound:
					old_id = None
					if image_name not in failing:
						log("INFO", f"Downloading Docker image {image_name} ({description})")

				if docker_client.images.pull(image_name).id != old_id:
					log("INFO", f"Downloaded Docker image {image_name} ({description})")
					if old_id:
						remove_replaced_image(image_name, old_id)
				failing.discard(image_name)
			except Exception as e:
				if image_name not in failing:
					log("ERROR", f"Error pulling Docker image {image_name} ({description}): {e}")
				failing.add(image_name)
				
		if manual:
			log("INFO", "Docker image check completed")
				
	except Exception as e:
		log("ERROR", f"Error in pull_images: {str(e)}")

def check_image_exists(registry, image_name):
	"""Check if a Docker image exists locally"""
	if not docker_client:
		return False
	
	try:
		docker_client.images.get(full_image_name(registry, image_name))
		return True
	except docker.errors.ImageNotFound:
		return False
	except Exception as e:
		log("ERROR", f"Error checking if image exists: {str(e)}")
		return False

def pull_single_image(registry, image_name):
	"""Pull a single Docker image and return success status and message"""
	if not docker_client:
		return False, "Docker client not available"
	
	try:
		# Validate image name is not empty
		if not image_name or not image_name.strip():
			return False, "Image name cannot be empty"
		
		full_image = full_image_name(registry, image_name)
		log("INFO", f"Manually pulling Docker image {full_image}")
		try:
			old_id = docker_client.images.get(full_image).id
		except docker.errors.ImageNotFound:
			old_id = None
		docker_client.images.pull(full_image)
		if old_id:
			remove_replaced_image(full_image, old_id)
		log("INFO", f"Successfully pulled Docker image {full_image}")
		return True, f"Successfully pulled {full_image}"
		
	except Exception as e:
		error_msg = f"Error pulling Docker image {image_name}: {str(e)}"
		log("ERROR", error_msg)
		return False, error_msg

def get_images_status():
	"""Get status of all required images (downloaded/missing)"""
	if not docker_client:
		return {}
	
	try:
		from models.droplet import Droplet
		
		# Define all required images
		required_images = [
			{
				"id": "guac",
				"name": "Guacamole",
				"image": f"flowcaseweb/flowcase-guac:{__version__}",
				"description": "Guacamole VNC Server"
			}
		]
		
		# Add droplet images from database
		droplets = Droplet.query.all()
		for droplet in droplets:
			if droplet.container_docker_image is None:
				continue
				
			full_image = full_image_name(droplet.container_docker_registry, droplet.container_docker_image)
			required_images.append({
				"id": droplet.id,
				"name": droplet.display_name,
				"image": full_image,
				"description": f"Droplet: {droplet.display_name}"
			})
		
		status = {}
		local_images = docker_client.images.list()
		local_image_tags = []
		for image in local_images:
			local_image_tags.extend(image.tags)
		
		for img_info in required_images:
			# Check if image exists locally using exact match instead of substring
			exists = any(img_info["image"] == tag for tag in local_image_tags)
			
			status[img_info["id"]] = {
				"droplet_name": img_info["name"],
				"image": img_info["image"],
				"exists": exists,
				"description": img_info["description"]
			}
			
		return status
		
	except Exception as e:
		log("ERROR", f"Error getting images status: {str(e)}")
		return {}

def network_exists(network_name):
	"""Check if a Docker network exists"""
	if not docker_client:
		return False
	
	try:
		docker_client.networks.get(network_name)
		return True
	except docker.errors.NotFound:
		return False
	except Exception as e:
		log("ERROR", f"Error checking network existence: {str(e)}")
		return False

def ensure_default_network():
	"""Ensure the flowcase_default_network exists, creating it if necessary"""
	if not docker_client:
		return False
	
	try:
		if not network_exists("flowcase_default_network"):
			log("INFO", "flowcase_default_network not found, creating it")
			docker_client.networks.create("flowcase_default_network", driver="bridge")
			log("INFO", "Successfully created flowcase_default_network")
		return True
	except Exception as e:
		log("ERROR", f"Failed to create flowcase_default_network: {str(e)}")
		return False

def list_available_networks():
	"""List all available Docker networks"""
	if not docker_client:
		return []
	
	try:
		networks = docker_client.networks.list()
		return [{"id": network.id, "name": network.name} for network in networks]
	except Exception as e:
		log("ERROR", f"Error listing networks: {str(e)}")
		return []

def get_network_for_droplet(droplet):
	"""Get the appropriate network for a droplet, with fallback to default"""
	if not docker_client:
		return "flowcase_default_network"
	
	# If droplet has a specific network defined, use it
	if droplet.container_network and droplet.container_network.strip():
		network_name = droplet.container_network.strip()
		
		# Check if network exists
		if network_exists(network_name):
			return network_name
		else:
			log("WARNING", f"Network {network_name} specified for droplet {droplet.display_name} not found, falling back to default")
	
	# Ensure the default network exists before returning it
	ensure_default_network()
	
	return "flowcase_default_network"
