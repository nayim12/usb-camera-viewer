#!/usr/bin/env python3
"""Camera in the web browser without a window, for the service camera-web.
  python3 camera-web.py [port]        then open http://<address of this computer>:8080
The work is done by camera-test.py in the same folder. While its window is open, the window shows the page itself."""
import importlib.util, os, sys

spec = importlib.util.spec_from_file_location('camera_test', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'camera-test.py'))
camera = importlib.util.module_from_spec(spec)
spec.loader.exec_module(camera)
camera.web(int(sys.argv[1]) if len(sys.argv) > 1 else camera.PORT)
