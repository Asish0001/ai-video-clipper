import os
import tempfile
# Set before app imports: never point integration tests at a user's workspace.
os.environ['CLIPPER_DATA'] = tempfile.mkdtemp(prefix='clipper-test-')
