#!/usr/bin/env python3
"""
FlowRepository Dataset Downloader

Downloads all files from a FlowRepository dataset by scraping individual
file download links (since the ZIP download is broken).

Usage:
    Interactive (just double-click or run with no arguments):
        python download_flowrepo.py

    Command line:
        python download_flowrepo.py FR-FCM-Z2SS
        python download_flowrepo.py FR-FCM-Z2SS --email you@example.com
        python download_flowrepo.py FR-FCM-Z2SS --output-dir ./my_data
"""

import argparse
import getpass
import json
import os
import re
import sys
import time
import urllib3

import requests
from bs4 import BeautifulSoup

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

BASE_URL = "https://flowrepository.org"
CREDENTIALS_FILE = os.path.expanduser("~/.flowrepo_credentials")


def load_saved_credentials():
    """Load credentials from saved file if it exists."""
    if os.path.exists(CREDENTIALS_FILE):
        try:
            with open(CREDENTIALS_FILE, "r") as f:
                creds = json.load(f)
            if "email" in creds and "password" in creds:
                return creds
        except (json.JSONDecodeError, OSError):
            pass
    return None


def save_credentials(email, password):
    """Save credentials to a local file for future use."""
    with open(CREDENTIALS_FILE, "w") as f:
        json.dump({"email": email, "password": password}, f)
    os.chmod(CREDENTIALS_FILE, 0o600)
    print(f"Credentials saved to {CREDENTIALS_FILE}")


def get_credentials(args):
    """Get credentials from CLI args, saved file, or interactive prompt."""
    email = getattr(args, "email", None)
    password = getattr(args, "password", None)

    # If both provided via CLI, use them
    if email and password:
        return {"email": email, "password": password}

    # Check for saved credentials
    saved = load_saved_credentials()
    if saved:
        print(f"Found saved credentials for: {saved['email']}")
        use_saved = input("Use saved credentials? [Y/n]: ").strip().lower()
        if use_saved in ("", "y", "yes"):
            return saved

    # Prompt the user
    print("\nEnter your FlowRepository login credentials.")
    print("(Create a free account at https://flowrepository.org if you don't have one)\n")
    if not email:
        email = input("Email: ").strip()
    if not password:
        password = getpass.getpass("Password: ")

    if not email or not password:
        print("ERROR: Email and password are required.")
        sys.exit(1)

    # Offer to save
    save = input("Save credentials for next time? [y/N]: ").strip().lower()
    if save in ("y", "yes"):
        save_credentials(email, password)

    return {"email": email, "password": password}


def create_session():
    session = requests.Session()
    session.verify = False
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    })
    return session


def login(session, credentials):
    """Log in to FlowRepository using email/password form."""
    print("Logging in to FlowRepository...")

    r = session.get(f"{BASE_URL}/login")
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    # Find the email/password login form (action="/createpwd")
    form = soup.find("form", action="/createpwd")
    if not form:
        print("ERROR: Could not find login form on page.")
        return False

    token = form.find("input", attrs={"name": "authenticity_token"})
    payload = {
        "authenticity_token": token["value"] if token else "",
        "user_session[email]": credentials["email"],
        "user_session[password]": credentials["password"],
        "commit": "  Log-in with email and password  ",
    }

    r = session.post(f"{BASE_URL}/createpwd", data=payload, allow_redirects=True)
    r.raise_for_status()

    if "sign out" in r.text.lower() or "log out" in r.text.lower() or "sign_out" in r.text.lower():
        print("Login successful!")
        return True

    # Check for error messages
    soup = BeautifulSoup(r.text, "html.parser")
    for el in soup.find_all(class_=re.compile(r"error|flash|alert", re.I)):
        print(f"  Error: {el.get_text(strip=True)[:200]}")

    print("Login may have failed. Proceeding anyway...")
    return True


def get_experiment_id(session, dataset_id):
    """Get the numeric experiment ID from the dataset page (FR-FCM-XXXX -> numeric ID)."""
    r = session.get(f"{BASE_URL}/id/{dataset_id}", allow_redirects=True)
    r.raise_for_status()

    # The page contains a link like /experiments/2972/download_ziped_files
    match = re.search(r"/experiments/(\d+)/download_ziped_files", r.text)
    if match:
        return match.group(1)

    print(f"ERROR: Could not find experiment ID for {dataset_id}")
    return None


def find_file_links(session, experiment_id):
    """Parse the download page to find all individual file download links."""
    url = f"{BASE_URL}/experiments/{experiment_id}/download_ziped_files"
    print(f"Fetching download page: {url}")

    r = session.get(url)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")

    file_links = []

    # Find all download links in the download table
    # Pattern: /experiments/{id}/fcs_files/{file_id}/download
    # Pattern: /experiments/{id}/attachments/{att_id}/download
    download_table = soup.find("table", id="download-data-table")
    if not download_table:
        # Fallback: search entire page
        download_table = soup

    for a_tag in download_table.find_all("a", href=re.compile(r"/download$")):
        href = a_tag["href"]
        name = a_tag.get_text(strip=True)
        if not name:
            continue
        full_url = href if href.startswith("http") else BASE_URL + href
        file_links.append({"name": name, "url": full_url})

    return file_links


def download_file(session, url, output_dir, index, total, max_retries=3):
    """Download a single file to the output directory with retry support."""
    for attempt in range(1, max_retries + 1):
        try:
            r = session.get(url, stream=True, allow_redirects=True)
            r.raise_for_status()

            # Get filename from Content-Disposition header or URL
            filename = None
            cd = r.headers.get("Content-Disposition", "")
            if "filename=" in cd:
                match = re.search(r'filename[*]?=["\']?([^"\';\r\n]+)', cd)
                if match:
                    filename = match.group(1).strip()

            if not filename:
                filename = os.path.basename(url.split("?")[0].rstrip("/"))
            if not filename or filename == "download":
                filename = f"file_{index}"

            filepath = os.path.join(output_dir, filename)

            # Skip if already exists and has content
            if os.path.exists(filepath) and os.path.getsize(filepath) > 0:
                print(f"  [{index}/{total}] Skipping (exists): {filename}")
                return filepath

            total_size = int(r.headers.get("content-length", 0))
            size_str = f" ({total_size / 1024 / 1024:.1f} MB)" if total_size else ""
            print(f"  [{index}/{total}] Downloading: {filename}{size_str}")

            downloaded = 0
            with open(filepath, "wb") as f:
                for chunk in r.iter_content(chunk_size=8192):
                    f.write(chunk)
                    downloaded += len(chunk)

            print(f"           Done: {downloaded / 1024 / 1024:.2f} MB")
            return filepath

        except Exception as e:
            if attempt < max_retries:
                print(f"  Retry {attempt}/{max_retries}: {e}")
                time.sleep(2)
            else:
                raise


def interactive_mode():
    """Guided interactive mode for users who run the script without arguments."""
    print("=" * 60)
    print("  FlowRepository Dataset Downloader")
    print("=" * 60)
    print()
    print("This tool downloads dataset files from FlowRepository.org.")
    print("You will need a free FlowRepository account to use it.")
    print()

    # Get dataset ID
    dataset_id = input("Enter the dataset ID (e.g., FR-FCM-Z2SS): ").strip()
    if not dataset_id:
        print("ERROR: Dataset ID is required.")
        sys.exit(1)

    # Get output directory
    default_dir = dataset_id
    output_dir = input(f"Output folder (press Enter for '{default_dir}'): ").strip()
    if not output_dir:
        output_dir = default_dir

    # Build a simple namespace to mimic argparse output
    class Args:
        pass

    args = Args()
    args.dataset_id = dataset_id
    args.output_dir = output_dir
    args.max_retries = 3
    args.email = None
    args.password = None
    return args


def main():
    # If no arguments provided, use interactive mode
    if len(sys.argv) == 1:
        args = interactive_mode()
    else:
        parser = argparse.ArgumentParser(
            description="Download all files from a FlowRepository dataset.",
            epilog="Example: python download_flowrepo.py FR-FCM-Z2SS --email you@example.com",
        )
        parser.add_argument("dataset_id", help="Dataset ID (e.g., FR-FCM-Z2SS)")
        parser.add_argument("--output-dir", help="Output directory (default: ./<dataset_id>)")
        parser.add_argument("--max-retries", type=int, default=3, help="Max retries per file (default: 3)")
        parser.add_argument("--email", help="FlowRepository account email")
        parser.add_argument("--password", help="FlowRepository account password")
        args = parser.parse_args()

    output_dir = args.output_dir or args.dataset_id
    os.makedirs(output_dir, exist_ok=True)

    credentials = get_credentials(args)
    session = create_session()

    if not login(session, credentials):
        sys.exit(1)

    # Resolve dataset ID to numeric experiment ID
    print(f"\nResolving dataset {args.dataset_id}...")
    experiment_id = get_experiment_id(session, args.dataset_id)
    if not experiment_id:
        sys.exit(1)
    print(f"Experiment ID: {experiment_id}")

    # Find file links
    file_links = find_file_links(session, experiment_id)
    if not file_links:
        print("No files found to download.")
        sys.exit(1)

    print(f"\nFound {len(file_links)} file(s):")
    for fl in file_links:
        print(f"  - {fl['name']}")

    print(f"\nDownloading to: {output_dir}/\n")

    # Download each file
    failed = []
    for i, fl in enumerate(file_links, 1):
        try:
            download_file(session, fl["url"], output_dir, i, len(file_links), args.max_retries)
        except Exception as e:
            print(f"  FAILED: {fl['name']}: {e}")
            failed.append(fl["name"])

    # Summary
    print(f"\nDone! Downloaded {len(file_links) - len(failed)}/{len(file_links)} files to {output_dir}/")
    if failed:
        print("Failed files:")
        for name in failed:
            print(f"  - {name}")
        sys.exit(1)

    if len(sys.argv) == 1:
        # In interactive mode, pause so the window doesn't close immediately
        input("\nPress Enter to exit...")


if __name__ == "__main__":
    main()
