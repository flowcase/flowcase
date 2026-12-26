import sys
import time
from flask import Flask
import models
from __init__ import db, initialize_database_and_setup
from config.config import configure_app
import utils.settings
from utils.docker import cleanup_containers, init_docker, pull_images
from utils.logger import delete_old_logs

def loop(app):
	"""Runs for as long as the server does: pulls images and deletes old logs"""
	last_pull = last_cleanup = 0
	failing = set()
	while True:
		time.sleep(5)
		try:
			with app.app_context():
				if time.time() - last_cleanup >= 86400:
					last_cleanup = time.time()
					failing.clear()  # log images that still fail once a day
					delete_old_logs()
				interval = utils.settings.get("image_pull_interval")  # re-read so admin changes apply live
				if interval > 0 and time.time() - last_pull >= interval:
					last_pull = time.time()
					pull_images(failing)
		except Exception as e:
			print(f"Error in background loop: {e}")

def main(mode):
	init_docker()

	app = Flask(__name__)
	configure_app(app)
	db.init_app(app)

	if mode == "init":
		with app.app_context():
			initialize_database_and_setup()
		cleanup_containers(app)
		return

	loop(app)

if __name__ == "__main__":
	main(sys.argv[1])
