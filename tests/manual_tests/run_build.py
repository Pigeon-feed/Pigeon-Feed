import subprocess
import traceback
import os

try:
    print("Starting docker build inside tests/manual_tests...")
    # Use shell=True for Windows CLI compatibility
    # Build context is the parent directory (feed workspace root)
    # Dockerfile is tests/manual_tests/Dockerfile
    res = subprocess.run(
        'docker build -t pigeon-benchmark -f tests/manual_tests/Dockerfile .',
        shell=True, capture_output=True, text=True, cwd=os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    )
    
    output_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_output.txt")
    with open(output_path, "w") as f:
        f.write(f"Return code: {res.returncode}\n")
        f.write("Stdout:\n")
        f.write(res.stdout)
        f.write("\nStderr:\n")
        f.write(res.stderr)
    print("Docker build finished. Output written to build_output.txt")
except Exception as e:
    error_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_error.txt")
    with open(error_path, "w") as f:
        f.write("Exception trace:\n")
        traceback.print_exc(file=f)
    print("Docker build crashed. Exception written to build_error.txt")
