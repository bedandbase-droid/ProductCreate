import base64
import io
import json
import os
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import requests
import streamlit as st
from openai import OpenAI
from PIL import Image


st.set_page_config(
    page_title="That Couch Place Lifestyle Studio",
    page_icon="🛋️",
    layout="wide",
)


ROOMS = {
    "Lounge": "a welcoming residential lounge designed around the uploaded furniture",
    "Family Room": "a comfortable, practical family room with tasteful everyday decor",
    "TV Room": "a comfortable TV room with a discreet entertainment wall and relaxed styling",
    "Entertainment Room": "a polished entertainment room suitable for hosting friends and family",
    "Dining Room": "a well-proportioned dining room with an elegant but believable residential finish",
    "Kitchen": "a bright contemporary kitchen with an appropriate dining or seating area",
    "Bar": "a stylish upmarket bar interior with attractive ambient details",
    "Restaurant": "a professionally designed restaurant interior with realistic table spacing",
    "Hotel Room": "a refined hotel room or suite with uncluttered commercial styling",
    "Kids Bedroom": "a cheerful, age-appropriate children's bedroom with safe practical decor",
    "Bedroom": "a calm, inviting bedroom with balanced decor and comfortable proportions",
    "Salon": "a polished modern beauty salon with a clean, welcoming atmosphere",
    "Wedding Venue": "an elegant wedding venue with refined decor that does not obscure the furniture",
    "Outdoor Area": "a realistic covered South African patio, veranda, garden or poolside setting",
}


STYLES = {
    "Auto-match the furniture": "Choose the room styling that best complements the uploaded furniture.",
    "Bright Scandinavian": "Light oak, warm whites, restrained natural textures and an airy Scandinavian mood.",
    "Cozy Contemporary": "Warm neutral tones, soft layered textures and relaxed contemporary decor.",
    "Modern Minimalist": "A serene, deliberately sparse interior with clean architectural lines, flat uncluttered surfaces, calm neutral colours, simple forms and only a few carefully selected decor pieces. Do not use a city-skyline penthouse treatment.",
    "Art Deco": "A sophisticated Art Deco interior with strong geometric forms, stepped or sunburst details, fluted surfaces, polished brass or gold accents, dark timber, marble and rich jewel-tone highlights. Keep it elegant and contemporary rather than theatrical.",
    "Industrial Loft": "Exposed brick or concrete, large windows, dark metal accents and softened industrial details.",
    "Luxury Lodge": "High ceilings, natural timber and stone, open views and refined lodge styling.",
    "Coastal Holiday Home": "Whitewashed or light floors, breezy textures, open doors and subtle coastal character.",
    "Modern South African": "Warm contemporary South African home styling with natural materials and generous light.",
    "Urban Penthouse Apartment": "A sophisticated luxury penthouse apartment with floor-to-ceiling windows overlooking a clear city skyline, sleek modern finishes, polished stone, refined metal accents, generous proportions and abundant natural daylight. The result must feel premium and aspirational, not compact or minimalist.",
    "Student Living": "Bright, practical and affordable student accommodation with uncluttered styling.",
    "Boutique Hotel": "Layered, sophisticated boutique-hotel decor with premium but believable finishes.",
    "Classic Elegant": "Timeless proportions, elegant detailing and a sophisticated neutral palette.",
    "Rustic Farmhouse": "Warm timber, tactile natural materials and relaxed contemporary farmhouse styling.",
}


CAMERAS = {
    "Google Shopping / product focus": "Medium-wide ecommerce composition; furniture large, unobstructed and instantly readable at thumbnail size.",
    "45-degree room view": "Natural 45-degree interior-photography angle showing the furniture and enough room context.",
    "Straight-on elevation": "Mostly straight-on view with corrected verticals and a balanced symmetrical composition.",
    "Wide interior": "Wide interior view while keeping the uploaded furniture prominent and clearly identifiable.",
    "Editorial magazine": "Premium interior editorial composition with realistic professional photography.",
}


def slugify(value):
    value = re.sub(r"[^a-zA-Z0-9]+", "-", value or "lifestyle-image")
    return value.strip("-").lower() or "lifestyle-image"


def get_secret(name, default=""):
    value = os.getenv(name, default)
    if value:
        return value
    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


def get_drive_config():
    """Read optional Google Drive settings on the main Streamlit thread."""
    folder_id = get_secret("GOOGLE_DRIVE_FOLDER_ID")
    service_account_info = None

    try:
        if "google_service_account" in st.secrets:
            service_account_info = dict(st.secrets["google_service_account"])
        else:
            raw_json = get_secret("GOOGLE_SERVICE_ACCOUNT_JSON")
            if raw_json:
                service_account_info = json.loads(raw_json)
    except Exception:
        service_account_info = None

    if folder_id and service_account_info:
        return {
            "folder_id": folder_id,
            "service_account_info": service_account_info,
        }
    return None


def uploaded_bytes(upload):
    upload.seek(0)
    data = upload.read()
    upload.seek(0)
    return data


def build_prompt(product_name, product_colour, room, style, camera, extra_instruction, image_count):
    references = "The first uploaded image is the hero product."
    if image_count > 1:
        references += (
            f" The remaining {image_count - 1} uploaded image(s) are supporting furniture pieces "
            "that must also be included accurately in the same scene."
        )

    return f"""
Create one photorealistic furniture lifestyle image for That Couch Place.

PRODUCT: {product_name or 'Use the uploaded furniture as the product reference.'}
PRODUCT COLOUR: {product_colour or 'Preserve the exact colour shown in the uploaded reference.'}
ROOM: {room} — {ROOMS[room]}
STYLE: {style} — {STYLES[style]}
CAMERA: {CAMERAS[camera]}

REFERENCE IMAGE RULES:
- {references}
- Preserve the exact identity and construction of every uploaded furniture piece.
- Preserve shape, proportions, dimensions, upholstery colour and texture, seams, cushions, buttons, studs, arms, legs, headboard panels, table bases and all other distinguishing details.
- The stated product colour is naming information and a preservation check. Do not recolour the uploaded furniture.
- Do not redesign, simplify, duplicate, merge or substitute any uploaded product.
- You have creative freedom over the room architecture, decor and secondary accessories only.
- Arrange the supplied pieces naturally together, with believable scale and perspective.
- Do not place decor in front of, on top of, or across the main selling features of the furniture.

COMMERCIAL LIGHTING:
- Use clean, bright, natural-looking professional interior lighting.
- The furniture must remain clearly visible in a small Google Shopping thumbnail.
- Retain realistic shadows, material texture and depth; avoid gloomy exposure, colour casts, blown highlights and dramatic darkness.
- Produce a polished ecommerce photograph with no text, logos, borders, watermarks or people.

ADDITIONAL DIRECTION:
{extra_instruction.strip() if extra_instruction.strip() else 'Use tasteful decor appropriate to the selected room and style.'}
""".strip()


@st.cache_resource
def job_executor():
    # Two workers allow one new request to be queued while another image is generating.
    return ThreadPoolExecutor(max_workers=2, thread_name_prefix="lifestyle")


def save_to_google_drive(image_bytes, filename, drive_config):
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    from googleapiclient.http import MediaIoBaseUpload

    credentials = service_account.Credentials.from_service_account_info(
        drive_config["service_account_info"],
        scopes=["https://www.googleapis.com/auth/drive.file"],
    )
    drive = build("drive", "v3", credentials=credentials, cache_discovery=False)
    media = MediaIoBaseUpload(io.BytesIO(image_bytes), mimetype="image/png", resumable=False)
    created = (
        drive.files()
        .create(
            body={"name": filename, "parents": [drive_config["folder_id"]]},
            media_body=media,
            fields="id,name,webViewLink",
            supportsAllDrives=True,
        )
        .execute()
    )
    return created


def generate_image(api_key, prompt, reference_images, size, quality, filename, drive_config):
    client = OpenAI(api_key=api_key)
    files = []
    for index, item in enumerate(reference_images, start=1):
        buffer = io.BytesIO(item["data"])
        buffer.name = item.get("name") or f"product-{index}.png"
        files.append(buffer)

    response = client.images.edit(
        model="gpt-image-1",
        image=files,
        prompt=prompt,
        input_fidelity="high",
        size=size,
        quality=quality,
        n=1,
    )

    result = response.data[0]
    if getattr(result, "b64_json", None):
        image_bytes = base64.b64decode(result.b64_json)
    elif getattr(result, "url", None):
        download = requests.get(result.url, timeout=90)
        download.raise_for_status()
        image_bytes = download.content
    else:
        raise RuntimeError("OpenAI returned no image data.")

    drive_file = None
    drive_error = None
    if drive_config:
        try:
            # Save before returning the image to the browser so a dropped
            # connection does not lose an otherwise completed generation.
            drive_file = save_to_google_drive(image_bytes, filename, drive_config)
        except Exception as error:
            drive_error = str(error)

    return {
        "image": image_bytes,
        "filename": filename,
        "drive_file": drive_file,
        "drive_error": drive_error,
    }


if "lifestyle_jobs" not in st.session_state:
    st.session_state.lifestyle_jobs = []


st.title("🛋️ That Couch Place Lifestyle Studio")
st.caption("Combine up to three furniture pieces in a bright, sales-ready lifestyle scene.")

with st.sidebar:
    st.header("API configuration")
    stored_api_key = get_secret("OPENAI_API_KEY")
    manual_api_key = st.text_input(
        "OpenAI API key",
        type="password",
        placeholder="Stored securely in Streamlit Secrets" if stored_api_key else "Enter your API key",
        help="Add OPENAI_API_KEY to Streamlit Secrets to avoid entering it each time.",
    )
    api_key = manual_api_key or stored_api_key
    drive_config = get_drive_config()
    st.divider()
    st.write("Generation runs in the background. You can prepare and submit another scene while an earlier job continues.")
    if drive_config:
        st.success("Automatic Google Drive saving is configured.")
    else:
        st.warning("Google Drive auto-save is not configured yet. Images must be downloaded manually.")


left, right = st.columns([1.05, 1], gap="large")

with left:
    st.subheader("1. Furniture")
    product_name = st.text_input("Product or collection name", placeholder="Example: Oasis Serenity Dining Set")
    product_colour = st.text_input("Product colour", placeholder="Example: Cream Beige")
    hero = st.file_uploader("Main furniture image (required)", type=["jpg", "jpeg", "png", "webp"], key="hero")
    supporting_1 = st.file_uploader("Second furniture piece (optional)", type=["jpg", "jpeg", "png", "webp"], key="support1")
    supporting_2 = st.file_uploader("Third furniture piece (optional)", type=["jpg", "jpeg", "png", "webp"], key="support2")

    previews = [item for item in (hero, supporting_1, supporting_2) if item]
    if previews:
        preview_columns = st.columns(len(previews))
        for column, upload in zip(preview_columns, previews):
            with column:
                st.image(Image.open(upload), caption=upload.name, use_container_width=True)

with right:
    st.subheader("2. Scene")
    room = st.selectbox("Room", list(ROOMS))
    style = st.selectbox("Room style", list(STYLES))
    camera = st.selectbox("Composition", list(CAMERAS))
    extra_instruction = st.text_area(
        "Extra instructions (optional)",
        placeholder="Example: Keep the windows on the left and use a light neutral rug.",
        height=100,
    )

    output_size_label = st.selectbox(
        "Image shape",
        ["Landscape (1536 × 1024)", "Square (1024 × 1024)", "Portrait (1024 × 1536)"],
    )
    size = {
        "Landscape (1536 × 1024)": "1536x1024",
        "Square (1024 × 1024)": "1024x1024",
        "Portrait (1024 × 1536)": "1024x1536",
    }[output_size_label]
    quality = st.selectbox("Quality", ["medium", "high"], index=0)

    if st.button("Generate lifestyle image", type="primary", use_container_width=True):
        if not api_key:
            st.error("Enter an OpenAI API key or add OPENAI_API_KEY to this app's Streamlit Secrets.")
        elif not hero:
            st.error("Upload the main furniture image first.")
        else:
            uploads = [item for item in (hero, supporting_1, supporting_2) if item]
            references = [{"name": item.name, "data": uploaded_bytes(item)} for item in uploads]
            prompt = build_prompt(
                product_name,
                product_colour,
                room,
                style,
                camera,
                extra_instruction,
                len(references),
            )
            job_id = uuid.uuid4().hex[:8]
            filename_base = "-".join(
                slugify(part)
                for part in (product_name, product_colour)
                if part and part.strip()
            )
            filename = f"{filename_base or 'lifestyle-image'}.png"
            future = job_executor().submit(
                generate_image,
                api_key,
                prompt,
                references,
                size,
                quality,
                filename,
                drive_config,
            )
            st.session_state.lifestyle_jobs.insert(
                0,
                {
                    "id": job_id,
                    "name": " — ".join(part for part in (product_name, product_colour) if part) or "Lifestyle image",
                    "filename": filename,
                    "created": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                    "prompt": prompt,
                    "future": future,
                    "status": "running",
                },
            )
            st.success(f"Generation {job_id} started. You can now prepare another scene.")


st.divider()
st.subheader("Generation queue")


@st.fragment(run_every=4)
def show_jobs():
    jobs = st.session_state.lifestyle_jobs
    if not jobs:
        st.info("No generations submitted in this session yet.")
        return

    for job in jobs:
        future = job.get("future")
        if job["status"] == "running" and future.done():
            try:
                result = future.result()
                job["image"] = result["image"]
                job["filename"] = result["filename"]
                job["drive_file"] = result["drive_file"]
                job["drive_error"] = result["drive_error"]
                job["status"] = "complete"
            except Exception as error:
                job["error"] = str(error)
                job["status"] = "failed"

        with st.container(border=True):
            title_col, status_col = st.columns([3, 1])
            title_col.markdown(f"**{job['name']}**  \n{job['created']} · Job `{job['id']}`")
            if job["status"] == "running":
                status_col.info("Generating…")
            elif job["status"] == "complete":
                status_col.success("Complete")
                st.image(job["image"], use_container_width=True)
                st.download_button(
                    "Download image",
                    job["image"],
                    file_name=job["filename"],
                    mime="image/png",
                    key=f"download-{job['id']}",
                )
                if job.get("drive_file"):
                    drive_name = job["drive_file"].get("name", job["filename"])
                    drive_link = job["drive_file"].get("webViewLink")
                    if drive_link:
                        st.success(f"Automatically saved to Google Drive: [{drive_name}]({drive_link})")
                    else:
                        st.success(f"Automatically saved to Google Drive: {drive_name}")
                elif job.get("drive_error"):
                    st.warning(
                        "The image was generated, but Google Drive saving failed. "
                        f"Download it now. Drive error: {job['drive_error']}"
                    )
            else:
                status_col.error("Failed")
                st.error(job.get("error", "The image request failed."))

            with st.expander("View the exact generation prompt"):
                st.code(job["prompt"], language=None)


show_jobs()
