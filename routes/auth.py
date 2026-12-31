import secrets
import socket
import os
import time
from flask import Blueprint, current_app, request, redirect, url_for, render_template, make_response, session, g, jsonify
from flask_login import login_user, logout_user, login_required, current_user
from sqlalchemy.sql import func
from __init__ import db, bcrypt, login_manager
from models.user import User, Group
from models.droplet import DropletInstance
from utils.logger import log
from utils.setup import needs_setup
from utils.permissions import Permissions
import utils.docker
import utils.settings

auth_bp = Blueprint('auth', __name__)

def password_error(password):
	return utils.settings.password_error(password)

_setup_complete = False

def setup_required():
	"""True until the first admin exists. Once false it stays false for this process."""
	global _setup_complete
	if _setup_complete:
		return False
	if needs_setup():
		return True
	_setup_complete = True
	return False

def expire_session():
	"""Ends a login that was inactive for too long. "Remember me" and external identity log the user in again."""
	if "_user_id" not in session:
		session.pop("last_seen", None)  # left by a logout, would end the next login at once
		return
	now = int(time.time())
	lifetime = utils.settings.get("session_lifetime_minutes") * 60
	if lifetime > 0 and now - session.get("last_seen", now) > lifetime:
		session.clear()
	elif request.endpoint not in (None, 'droplet.get_droplets', 'droplet.get_instances'):
		session["last_seen"] = now

@auth_bp.before_app_request
def before_request():
	"""
	Global before_request handler to ensure header authentication is processed on all routes.
	This ensures that header-based authentication works even when users access protected routes directly.
	"""
	# Nothing works until the first admin account has been created
	if request.endpoint and not request.endpoint.startswith('static') and request.endpoint != 'auth.setup' and setup_required():
		return redirect(url_for('auth.setup'))

	# Must run before anything reads current_user
	if not (request.endpoint and request.endpoint.startswith('static')):
		expire_session()

	# Skip authentication check for static files and certain endpoints
	if request.endpoint and (request.endpoint.startswith('static') or
							request.endpoint in ['auth.login', 'auth.logout']):
		return
	
	# Only check external identity if user is not already authenticated
	if not current_user.is_authenticated:
		try:
			if check_external_identity():
				log("INFO", f"User authenticated via header authentication on route: {request.endpoint}")
		except Exception as e:
			log("ERROR", f"Error in before_request header authentication: {str(e)}")

	# A user who must reset their password can only reach the reset page (static files, login and logout returned above)
	if current_user.is_authenticated and current_user.force_password_reset and request.endpoint != 'auth.change_password':
		if request.path.startswith('/api/') or request.path.startswith('/droplet_connect'):
			return jsonify({"success": False, "error": "Password change required"}), 403
		return redirect(url_for('auth.change_password'))

@login_manager.user_loader
def load_user(auth_token):
	return User.query.filter_by(auth_token=auth_token).first()

def user_exists(username):
	"""Check if a user exists"""
	return User.query.filter(func.lower(User.username) == func.lower(username)).first() is not None

def create_external_user(username):
	"""Create a user with a random password and no group membership"""
	# Generate a random password
	random_password = secrets.token_urlsafe(12)
	
	# Get the unassigned group
	unassigned_group = Group.query.filter_by(display_name="Unassigned").first()
	group_id = f"{unassigned_group.id}" if unassigned_group else ""
	
	# Create the user with lowercase username
	user = create_user(username, random_password, group_id, usertype="External")
	
	log("INFO", f"Created external user {username} with random password")
	return user

def from_nginx():
	"""True only if the TCP peer is the flowcase-nginx container (ProxyFix rewrites remote_addr, so read the original)."""
	peer = request.environ.get('werkzeug.proxy_fix.orig', {}).get('REMOTE_ADDR') or request.remote_addr
	try:
		return peer in socket.gethostbyname_ex("flowcase-nginx")[2]
	except OSError:
		return False

def from_traefik():
	"""True only if nginx got the request from the Traefik container. Only meaningful after from_nginx(): remote_addr is then the client address nginx appended."""
	try:
		containers = utils.docker.docker_client.containers.list(filters={"label": "com.docker.compose.service=traefik"})
		return any(request.remote_addr == network["IPAddress"]
			for container in containers
			for network in container.attrs["NetworkSettings"]["Networks"].values())
	except Exception as e:
		log("ERROR", f"Could not look up the Traefik container: {str(e)}")
		return False

def check_external_identity():
	"""Check if external identity is enabled and log in the user if it is"""
	# Anything a visitor can trigger without logging in goes to the container log only, so it cannot fill the database
	ext_identity = None
	auth_method = "unknown"
	
	# Check if Traefik + Authentik header-based authentication is enabled
	if os.environ.get('FLOWCASE_TRAEFIK_AUTHENTIK') == '1':
		# Priority: Header-based authentication via Traefik + Authentik
		authentik_username = request.headers.get('X-Authentik-Username')
		if authentik_username and not (from_nginx() and from_traefik()):
			# Desktop containers share the network with this app and nginx, and nginx relays the header from any client
			current_app.logger.warning("Ignoring X-Authentik-Username header: request did not come from Traefik through nginx")
			authentik_username = None
		if authentik_username and authentik_username.strip():
			ext_identity = authentik_username.strip()
			auth_method = "Traefik + Authentik header"
		else:
			current_app.logger.warning("FLOWCASE_TRAEFIK_AUTHENTIK is enabled but X-Authentik-Username header is missing or empty")
			# Fall back to environment variable method
			ext_identity = os.environ.get('FLOWCASE_EXT_USER')
			if ext_identity:
				auth_method = "environment variable (fallback)"
	else:
		# Default: Environment variable method
		ext_identity = os.environ.get('FLOWCASE_EXT_USER')
		if ext_identity:
			auth_method = "environment variable"
	
	# Process external identity if found
	if ext_identity:
		try:
			user = User.query.filter(func.lower(User.username) == func.lower(ext_identity)).first()
			if user:
				login_user(user)
				log("INFO", f"User {user.username} logged in via external identity ({auth_method})")
				return True
			else:
				# Create the user if it doesn't exist
				user = create_external_user(ext_identity)
				login_user(user)
				log("INFO", f"Created and logged in external user {user.username} via {auth_method}")
				return True
		except Exception as e:
			log("ERROR", f"Failed to process external identity authentication for {ext_identity}: {str(e)}")
			return False
	
	return False

@auth_bp.route('/')
def index():
	# Check for external identity login first
	if check_external_identity():
		return redirect(url_for('auth.dashboard'))
	
	if current_user.is_authenticated:
		return redirect(url_for('auth.dashboard'))
	return render_template('login.html', error=session.pop('error', None))

@auth_bp.route('/setup', methods=['GET', 'POST'])
def setup():
	"""First-run page: create the admin account. Only available while no admin exists."""
	global _setup_complete
	if not setup_required():
		return redirect(url_for('auth.index'))

	error = None
	if request.method == 'POST':
		username = request.form.get('username', '').strip().lower()
		password = request.form.get('password', '')
		if not username or ' ' in username:
			error = "Username is required and cannot contain spaces."
		elif password_error(password):
			error = password_error(password)
		elif password != request.form.get('confirm_password', ''):
			error = "Passwords do not match."
		elif not needs_setup():  # someone else finished setup while this form was open
			return redirect(url_for('auth.index'))
		else:
			admin_group = Group.query.filter_by(display_name='Admin').first()
			user_group = Group.query.filter_by(display_name='User').first()
			user = create_user(username, password, f"{admin_group.id},{user_group.id}", protected=True)
			_setup_complete = True
			log("INFO", f"Created admin account {user.username} through first-time setup")
			login_user(user)
			return redirect(url_for('auth.dashboard'))

	return render_template('setup.html', error=error)

@auth_bp.route('/dashboard')
@login_required
def dashboard():
	return render_template('dashboard.html')

@auth_bp.route('/login', methods=['POST'])
def login():
	username = request.form['username']
	password = request.form['password']
	remember = request.form.get('remember', False)
	user = User.query.filter(func.lower(User.username) == func.lower(username)).first()
	
	if user and bcrypt.check_password_hash(user.password, password.encode()[:72]):
		login_user(user, remember=remember)

		return redirect(url_for('auth.dashboard'))
	else:
		log("WARNING", f"Failed login for {username[:80]!r} from {request.remote_addr}")
		session['error'] = "Invalid username or password."
		return redirect(url_for('auth.index'))

@auth_bp.route('/account/password', methods=['GET', 'POST'])
@login_required
def change_password():
	forced = current_user.force_password_reset
	if not (forced or current_user.has_permission(Permissions.CHANGE_PASSWORD)):
		return redirect(url_for('auth.dashboard'))

	error = None
	if request.method == 'POST':
		current_password = request.form.get('current_password', '')
		new_password = request.form.get('new_password', '')
		if not bcrypt.check_password_hash(current_user.password, current_password.encode()[:72]):
			error = "Current password is incorrect."
		elif password_error(new_password):
			error = password_error(new_password)
		elif new_password != request.form.get('confirm_password', ''):
			error = "New passwords do not match."
		elif new_password == current_password:
			error = "New password must be different from the current one."
		else:
			current_user.password = bcrypt.generate_password_hash(new_password).decode('utf-8')
			current_user.force_password_reset = False
			current_user.auth_token = generate_auth_token()
			db.session.commit()
			# Every other login has ended; keep this one
			login_user(User.query.get(current_user.id), remember='remember_token' in request.cookies)
			log("INFO", f"User {current_user.username} changed their password")
			return redirect(url_for('auth.dashboard'))

	return render_template('change_password.html', error=error, forced=forced)

@auth_bp.route('/logout', methods=['POST'])
@login_required
def logout():
	logout_user()
	
	# Check if Traefik + Authentik is enabled
	if os.environ.get('FLOWCASE_TRAEFIK_AUTHENTIK') == '1':
		# Redirect to Authentik logout URL
		hostname = request.host.split(':')[0]
		authentik_logout_url = f"https://authentik.{hostname}/flows/-/default/invalidation/"
		response = make_response(redirect(authentik_logout_url))
	else:
		# Use default logout behavior
		response = make_response(redirect(url_for('auth.index')))
	
	return response

@auth_bp.route('/droplet_connect/<string:instance_id>', methods=['GET'])
def droplet_connect(instance_id):
	"""
	nginx auth_request target for /desktop/<instance_id>/...
	Allows only the instance owner, using the normal login session.
	"""
	from utils.permissions import can_access_instance

	if not current_user.is_authenticated:
		current_app.logger.warning(f"Droplet connection denied for instance {instance_id}: no logged-in session on the request")
		return make_response("", 401)

	instance = DropletInstance.query.filter_by(id=instance_id).first()
	if not instance or not can_access_instance(current_user, instance):
		log("WARNING", f"Droplet connection denied for user {current_user.username} to instance {instance_id}")
		return make_response("", 403)

	return make_response("", 200)

@auth_bp.route('/droplet_connect', methods=['GET'])
def droplet_connect_legacy():
	"""Instances created before per-instance auth still call this path; they must be recreated"""
	current_app.logger.warning("Droplet connection denied: this instance's nginx config is outdated, destroy it and start a new one")
	return make_response("", 401)

def generate_auth_token() -> str:
	return secrets.token_urlsafe(48)

def create_user(username, password, groups, usertype="Internal", protected=False):
	# Convert username to lowercase for case-insensitive handling
	user = User(username=username.lower(), password=bcrypt.generate_password_hash(password).decode('utf-8'),
				groups=groups, auth_token=generate_auth_token(), usertype=usertype, protected=protected)
	db.session.add(user)
	db.session.commit()
	return user