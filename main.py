def main():
    """Start the local Streamlit interface."""
    import subprocess
    import sys
    from pathlib import Path
    raise SystemExit(subprocess.call([sys.executable, '-m', 'streamlit', 'run', str(Path(__file__).with_name('app.py'))]))


if __name__ == "__main__":
    main()
