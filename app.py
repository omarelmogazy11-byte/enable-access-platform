import html
import io
import os
import shutil
import subprocess
from pathlib import Path
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pypdf import PdfReader
from docx import Document

app = FastAPI(title="Enable Access API", version="1.0.0")
origins = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins or ["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)

STATIC_DIR = Path(__file__).parent / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
MAX_BYTES = int(os.getenv("MAX_UPLOAD_MB", "10")) * 1024 * 1024

BRAILLE_TABLES = {
    "ar": {"g1": "ar-ar-g1.utb", "g2": "ar-ar-g1.utb"},
    "en": {"g1": "en-ueb-g1.ctb", "g2": "en-ueb-g2.ctb"},
    "fr": {"g1": "fr-bfu-comp6.utb", "g2": "fr-bfu-g2.ctb"},
}
GOOGLE_VOICES = {
    "ar": ("ar-XA", "ar-XA-Wavenet-B"),
    "en": ("en-US", "en-US-Neural2-F"),
    "fr": ("fr-FR", "fr-FR-Neural2-A"),
}
AZURE_VOICES = {
    "ar": ("ar-EG", "ar-EG-SalmaNeural"),
    "en": ("en-US", "en-US-JennyNeural"),
    "fr": ("fr-FR", "fr-FR-DeniseNeural"),
}
CORE_GLOSSARY = {
    "esl": {"مرحبا": "WAVE_HELLO", "اهلا": "WAVE_HELLO", "شكرا": "THANK_YOU", "نعم": "NOD_YES", "لا": "SHAKE_NO", "مساعدة": "HELP_SIGN", "كتاب": "OPEN_BOOK", "صوت": "LISTEN_EAR"},
    "asl": {"hello": "WAVE_HELLO", "hi": "WAVE_HELLO", "thank": "THANK_YOU", "thanks": "THANK_YOU", "yes": "NOD_YES", "no": "SHAKE_NO", "help": "HELP_SIGN", "book": "OPEN_BOOK", "audio": "LISTEN_EAR"},
    "lsf": {"bonjour": "WAVE_HELLO", "merci": "THANK_YOU", "oui": "NOD_YES", "non": "SHAKE_NO", "aide": "HELP_SIGN", "livre": "OPEN_BOOK", "audio": "LISTEN_EAR"},
}

def extract_text(filename: str, data: bytes) -> str:
    ext = Path(filename).suffix.lower()
    if ext not in {".txt", ".pdf", ".docx"}:
        raise ValueError("Unsupported file type. Upload PDF, DOCX, or TXT.")
    if ext == ".txt":
        for enc in ("utf-8", "utf-16", "cp1256", "latin-1"):
            try:
                return data.decode(enc).strip()
            except UnicodeDecodeError:
                continue
        raise ValueError("Unable to decode text file.")
    if ext == ".pdf":
        reader = PdfReader(io.BytesIO(data))
        text = "\n".join(p.extract_text() or "" for p in reader.pages).strip()
        if not text:
            raise ValueError("No selectable text found in PDF.")
        return text
    doc = Document(io.BytesIO(data))
    text = "\n".join(p.text for p in doc.paragraphs if p.text.strip()).strip()
    if not text:
        raise ValueError("Document contains no readable text.")
    return text

async def resolve_input(text: str | None, file: UploadFile | None) -> str:
    if file is not None and file.filename:
        raw = await file.read()
        try:
            if len(raw) > MAX_BYTES:
                raise HTTPException(status_code=413, detail="File exceeds size limit.")
            return extract_text(file.filename, raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        finally:
            await file.close()
            del raw
    if text and text.strip():
        return text.strip()
    raise HTTPException(status_code=400, detail="Provide text or a file.")

def translate_braille(text: str, lang: str, grade: str) -> str:
    lk = lang if lang in BRAILLE_TABLES else "en"
    table = BRAILLE_TABLES[lk].get(grade, BRAILLE_TABLES[lk]["g1"])
    if shutil.which("lou_translate"):
        proc = subprocess.run(["lou_translate", "--forward", f"unicode.dis,{table}"], input=text, text=True, capture_output=True, timeout=20)
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    raise RuntimeError("Liblouis unavailable.")

def chunk_text(text: str, limit: int = 2400) -> list[str]:
    words, chunks, cur, length = text.split(), [], [], 0
    for w in words:
        if length + len(w) + 1 > limit and cur:
            chunks.append(" ".join(cur))
            cur, length = [w], len(w)
        else:
            cur.append(w)
            length += len(w) + 1
    if cur:
        chunks.append(" ".join(cur))
    return chunks or [text[:limit]]

def synth_audio(text: str, lang: str, rate: float) -> tuple[bytes, str]:
    mode = os.getenv("TTS_PROVIDER", "auto").lower().strip()
    has_g = bool(os.getenv("GOOGLE_APPLICATION_CREDENTIALS", "").strip()) or bool(os.getenv("K_SERVICE", ""))
    has_a = bool(os.getenv("AZURE_SPEECH_KEY", "").strip())
    order = ["google", "azure"] if mode == "google" else ["azure", "google"] if mode == "azure" else ([p for p, ok in [("google", has_g), ("azure", has_a)] if ok])
    errors = []
    for p in order:
        try:
            if p == "google":
                from google.cloud import texttospeech
                client = texttospeech.TextToSpeechClient()
                lc, vn = GOOGLE_VOICES.get(lang, GOOGLE_VOICES["en"])
                voice = texttospeech.VoiceSelectionParams(language_code=lc, name=vn)
                cfg = texttospeech.AudioConfig(audio_encoding=texttospeech.AudioEncoding.MP3, speaking_rate=max(0.5, min(2.0, rate)))
                buf = io.BytesIO()
                for c in chunk_text(text, 2800):
                    buf.write(client.synthesize_speech(input=texttospeech.SynthesisInput(text=c), voice=voice, audio_config=cfg).audio_content)
                return buf.getvalue(), "google"
            import azure.cognitiveservices.speech as speechsdk
            sc = speechsdk.SpeechConfig(subscription=os.getenv("AZURE_SPEECH_KEY", "").strip(), region=os.getenv("AZURE_SPEECH_REGION", "eastus").strip())
            sc.set_speech_synthesis_output_format(speechsdk.SpeechSynthesisOutputFormat.Audio16Khz32KBitRateMonoMp3)
            syn = speechsdk.SpeechSynthesizer(speech_config=sc, audio_config=None)
            lc, vn = AZURE_VOICES.get(lang, AZURE_VOICES["en"])
            pct = f"{int((max(0.5, min(2.0, rate)) - 1.0) * 100):+d}%"
            buf = io.BytesIO()
            for c in chunk_text(text, 2400):
                ssml = f"<speak version='1.0' xml:lang='{lc}'><voice name='{vn}'><prosody rate='{pct}'>{html.escape(c)}</prosody></voice></speak>"
                res = syn.speak_ssml_async(ssml).get()
                if res.reason == speechsdk.ResultReason.SynthesizingAudioCompleted:
                    buf.write(res.audio_data)
                else:
                    raise RuntimeError(str(res.reason))
            return buf.getvalue(), "azure"
        except Exception as exc:
            errors.append(f"{p}: {exc}")
    raise RuntimeError("TTS not configured or failed: " + "; ".join(errors))

@app.get("/health")
def health():
    return {"status": "ok", "service": "Enable Access"}

@app.get("/", response_class=HTMLResponse)
def index():
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")

@app.post("/api/braille")
async def api_braille(lang: str = Form("ar"), grade: str = Form("g1"), text: str | None = Form(None), file: UploadFile | None = File(None)):
    content = await resolve_input(text, file)
    return JSONResponse({"lang": lang, "grade": grade, "braille": translate_braille(content, lang, grade), "chars": len(content)})

@app.post("/api/braille/download")
async def api_braille_dl(lang: str = Form("ar"), grade: str = Form("g1"), text: str | None = Form(None), file: UploadFile | None = File(None)):
    content = await resolve_input(text, file)
    br = translate_braille(content, lang, grade)
    return Response(content=br.encode("utf-8"), media_type="text/plain; charset=utf-8", headers={"Content-Disposition": f'attachment; filename="enable-access-{lang}.brf"'})

@app.post("/api/audio")
async def api_audio(lang: str = Form("ar"), rate: float = Form(1.0), text: str | None = Form(None), file: UploadFile | None = File(None)):
    content = await resolve_input(text, file)
    try:
        audio_bytes, provider = synth_audio(content, lang, rate)
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    return Response(content=audio_bytes, media_type="audio/mpeg", headers={"Content-Disposition": f'attachment; filename="enable-access-{lang}.mp3"', "X-TTS-Provider": provider})

@app.post("/api/sign/prepare")
async def api_sign(sign_lang: str = Form("esl"), text: str | None = Form(None), file: UploadFile | None = File(None)):
    content = await resolve_input(text, file)
    sl = sign_lang if sign_lang in CORE_GLOSSARY else "esl"
    gl = CORE_GLOSSARY[sl]
    seq = []
    for t in [x.strip(".,!?;:،؛") for x in content.split() if x.strip()][:80]:
        k = t.lower()
        seq.append({"type": "sign", "word": t, "gesture": gl[k]} if k in gl else {"type": "fingerspell", "word": t, "letters": [c for c in t if c.isalnum()]})
    return JSONResponse({"sign_lang": sl, "sequence": seq})
