import re

from app.config import settings
from app.master_data import (
    BUMN_KEYWORDS,
    FOREIGN_UNIVERSITY_HINTS,
    KHP_ACTIVITY_MASTER,
    KHP_MASTER_OPTIONS,
    KHP_ROLE_MASTER,
    PTN_KEYWORDS,
    PTS_KEYWORDS,
)
from app.services.field_extractor import ExtractedValue

_KHP_GROUP_LABELS = {
    int(option["id"]): str(option["label"])
    for option in KHP_MASTER_OPTIONS["kelompok_kegiatan"]
}
_KHP_GROUP_BY_ACTIVITY = {
    label: _KHP_GROUP_LABELS.get(int(group_id))
    for _, label, group_id in KHP_ACTIVITY_MASTER
}
_KHP_ROLE_LABELS = {label for _, label in KHP_ROLE_MASTER}
OPTIONAL_EMPTY_FIELDS = frozenset(
    {
        "waktu_mulai_pelaksanaan",
        "waktu_selesai_pelaksanaan",
    }
)

FALLBACK_PLACEHOLDERS = {
    "nomor_bukti_fisik_nomor_sertifikasi": "Tanpa Nomor",
    "waktu_mulai_pelaksanaan": "Tanpa Tanggal",
    "waktu_selesai_pelaksanaan": "Tanpa Tanggal",
    "penyelenggara_kegiatan": "Tanpa Penyelenggara",
    "nama_kegiatan_sertifikasi": "Tanpa Nama Kegiatan",
}


def map_fields_to_form(extracted: dict[str, ExtractedValue], tahun_akademik: str, bukti_fisik: str) -> dict[str, ExtractedValue]:
    full_text = (extracted.get("full_text") or ExtractedValue("", 0, "")).value or ""
    upper = full_text.upper()
    raw_role = (extracted.get("raw_role") or ExtractedValue(None, 0, "")).value or ""
    role_upper = raw_role.upper()
    activity = (extracted.get("nama_kegiatan_sertifikasi") or ExtractedValue("", 0, "")).value or ""
    organizer = (extracted.get("penyelenggara_kegiatan") or ExtractedValue("", 0, "")).value or ""

    mapped: dict[str, ExtractedValue] = {}
    mapped["tahun_akademik"] = ExtractedValue(tahun_akademik, 1.0, "user_input")
    mapped["bukti_fisik"] = ExtractedValue(bukti_fisik or "Sertifikat", 1.0, "user_input")

    extracted_activity = extracted.get("jenis_kegiatan")
    if extracted_activity is not None and extracted_activity.value in _KHP_GROUP_BY_ACTIVITY:
        mapped["jenis_kegiatan"] = extracted_activity
        group_label = _KHP_GROUP_BY_ACTIVITY.get(str(extracted_activity.value))
        mapped["kelompok_kegiatan"] = ExtractedValue(
            group_label,
            extracted_activity.confidence,
            extracted_activity.source,
        )
    else:
        kelompok, jenis = map_kelompok_dan_jenis(upper, role_upper, activity, organizer)
        mapped["kelompok_kegiatan"] = ExtractedValue(kelompok, 0.86, "rule_mapper")
        mapped["jenis_kegiatan"] = ExtractedValue(jenis, 0.86, "rule_mapper")

    if "tingkat" in extracted and extracted["tingkat"].value:
        mapped["tingkat"] = extracted["tingkat"]
        tingkat = extracted["tingkat"].value
    else:
        tingkat, tingkat_conf = map_tingkat_v8(full_text, organizer, upper, activity, raw_role)
        mapped["tingkat"] = ExtractedValue(tingkat, tingkat_conf, "rule_mapper")

    extracted_role = extracted.get("prestasi_partisipasi_jabatan")
    if extracted_role is not None and extracted_role.value in _KHP_ROLE_LABELS:
        mapped["prestasi_partisipasi_jabatan"] = extracted_role
    else:
        jabatan = map_jabatan(raw_role)
        mapped["prestasi_partisipasi_jabatan"] = ExtractedValue(
            jabatan, 0.84 if jabatan else 0.0, "rule_mapper"
        )

    passthrough_fields = [
        "nama_kegiatan_sertifikasi",
        "waktu_mulai_pelaksanaan",
        "waktu_selesai_pelaksanaan",
        "penyelenggara_kegiatan",
        "nomor_bukti_fisik_nomor_sertifikasi",
    ]
    for field in passthrough_fields:
        ev = extracted.get(field, ExtractedValue(None, 0.0, "missing"))
        val_str = str(ev.value).strip() if ev.value is not None else ""
        if not val_str or val_str.lower() in {"-", "null", "none"}:
            placeholder = FALLBACK_PLACEHOLDERS.get(field)
            if placeholder:
                ev = ExtractedValue(placeholder, 0.0, "placeholder")
        mapped[field] = ev
    if "jenis_penyelenggara" in extracted and extracted["jenis_penyelenggara"].value:
        mapped["jenis_penyelenggara"] = extracted["jenis_penyelenggara"]
    else:
        organizer_val = (extracted.get("penyelenggara_kegiatan") or ExtractedValue("", 0, "")).value or ""
        jenis_penyelenggara = map_jenis_penyelenggara(upper, tingkat, organizer_val)
        mapped["jenis_penyelenggara"] = ExtractedValue(jenis_penyelenggara, 0.90, "rule_mapper_strict")

    return validate_with_needs_review(mapped)


def map_kelompok_dan_jenis(upper: str, role_upper: str, activity: str, organizer: str) -> tuple[str, str]:
    activity_upper = (activity or "").upper()
    organizer_upper = (organizer or "").upper()

    # Panitia/committee harus diprioritaskan sebelum keyword kegiatan/organisasi
    if any(k in role_upper for k in ["PANITIA", "COMMITTEE"]):
        return "Kegiatan Bidang Organisasi dan Kepemimpinan", "Panitia Dalam Suatu Kegiatan Kemahasiswaan"

    if "PKKMB" in upper or "PENGENALAN KEHIDUPAN KAMPUS" in upper:
        return "Kegiatan Wajib Universitas", "Peserta PKKMB"

    if any(k in role_upper for k in ["MENTERI", "KETUA", "SEKRETARIS", "ANGGOTA", "PENGURUS"]):
        return "Kegiatan Bidang Organisasi dan Kepemimpinan", "Pengurus Organisasi"

    # Seminar/talkshow/workshop dengan status peserta tidak boleh otomatis menjadi
    # Pengurus Organisasi hanya karena penyelenggaranya HIMA/BEM. Prioritas konteks
    # kegiatan ditempatkan sebelum keyword organisasi penyelenggara.
    if any(k in upper for k in ["SEMINAR", "TALKSHOW", "WORKSHOP", "WEBINAR", "LOMBA", "COMPETITION", "BRIEF", "SPECTA"]):
        return "Kegiatan Bidang Penalaran dan Keilmuan", "--"

    if any(k in upper for k in ["KEPENGURUSAN", "ORGANISASI", "BEM", "HIMA", "STUDENT ASSOCIATION"]):
        return "Kegiatan Bidang Organisasi dan Kepemimpinan", "Pengurus Organisasi"

    return "Kegiatan Lainnya", "--"


def map_tingkat(upper_text: str) -> str:
    """Map certificate scope/level to the form's Tingkat field.

    Rule order matters. For student association certificates, HIMA/IM context in the
    signature area is more specific than generic Faculty/Dean text, because many
    department/program-study associations still use faculty dean signatures.
    """
    # Direktur Kemahasiswaan biasanya level universitas; prioritaskan sebelum aturan lain.
    if "DIREKTUR KEMAHASISWAAN" in upper_text or "DIRECTOR OF STUDENT" in upper_text:
        return "Universitas"

    # Aturan dari kebutuhan form:
    # - Jika ada HIMA/Himpunan Mahasiswa/IM/Ikatan Mahasiswa pada konteks tanda tangan
    #   dan dokumen punya konteks/logo Universitas Airlangga, levelnya Departemen/Program Studi.
    # - Jika konteks HIMA/IM ada tetapi tidak ada konteks/logo Universitas Airlangga,
    #   levelnya Nasional.
    if has_student_association_signature_context(upper_text):
        if has_airlangga_affiliation_context(upper_text):
            return "Departemen/Program Studi"
        return "Nasional"

    # Program studi/departemen lebih spesifik daripada fakultas.
    if any(k in upper_text for k in ["PROGRAM STUDI", "DEPARTEMEN", "DEPARTMENT", "STUDY PROGRAM"]):
        return "Departemen/Program Studi"
    if any(k in upper_text for k in ["DEKAN", "DEAN", "FAKULTAS", "FACULTY", "FTMM", "FAKULTAS TEKNOLOGI MAJU"]):
        return "Fakultas"
    if any(k in upper_text for k in ["UKM", "UNIT KEGIATAN MAHASISWA"]):
        return "Lainnya"
    if any(k in upper_text for k in ["UNIVERSITAS", "UNIVERSITY", "UNAIR", "AIRLANGGA"]):
        return "Universitas"
    return "Nasional"


def map_tingkat_v8(
    full_text: str,
    organizer: str | None,
    upper_text: str,
    activity: str = "",
    raw_role: str = "",
) -> tuple[str, float]:
    """v8 tingkat pipeline: router rule-based -> LLM f_bias (opsional) -> legacy.

    Router berprecision >=95% (diukur pada 74 cert GT v8). LLM hanya dipakai
    bila ENABLE_LLM_TINGKAT=true; tanpa Ollama pipeline tetap deterministik.
    Returns (label, confidence).
    """
    from app.services.tingkat_router import route_tingkat

    routed = route_tingkat(full_text or "", organizer or "")
    if routed:
        return routed, 0.99

    if settings.enable_llm_tingkat:
        from app.services.llm_tingkat import infer_tingkat

        known = {
            "nama_kegiatan_sertifikasi": activity,
            "penyelenggara_kegiatan": organizer,
            "raw_role": raw_role,
        }
        if settings.enable_khp_master_staging:
            llm_val = infer_tingkat(
                full_text,
                known,
                khp_master_staging=True,
            )
        else:
            llm_val = infer_tingkat(full_text, known)
        if llm_val:
            return llm_val, 0.85

    return map_tingkat(upper_text), (
        0.88 if map_tingkat(upper_text) in ["Fakultas", "Universitas", "Departemen/Program Studi", "Lainnya"] else 0.70
    )


def has_airlangga_affiliation_context(upper_text: str) -> bool:
    """Detect explicit Universitas Airlangga/UNAIR context only.

    For the HIMA/IM/Ikatan Mahasiswa -> Tingkat rule, FTMM/Fakultas text is
    intentionally not enough. The rule requires explicit Universitas Airlangga
    or UNAIR evidence so that HIMA/IM certificates without that context map to
    Nasional.
    """
    airlangga_markers = [
        "UNIVERSITAS AIRLANGGA",
        "UNIVERSITAS AIRLANGCA",  # common OCR confusion
        "UNAIR",
        "AIRLANGGA",
    ]
    return any(marker in upper_text for marker in airlangga_markers)


def has_student_association_signature_context(upper_text: str) -> bool:
    """Detect HIMA/IM/student association terms in signature-like context.

    This intentionally does not treat every body mention of "Himpunan Mahasiswa" as
    signature context. It looks for association terms near signer roles such as
    Ketua/Pembina/President/Chief/Coordinator, or explicit English signature wording.
    """
    association_patterns = [
        r"HIMA[A-Z0-9]*",                 # HIMA, HIMANO, HIMATESDA, etc.
        r"HIMPUNAN\s+MAHASISWA",
        r"IKATAN\s+MAHASISWA",
        r"(?<![A-Z0-9])IM(?![A-Z0-9])",
        r"STUDENT\s+ASSOCIATION",
    ]
    signer_patterns = [
        r"KETUA",
        r"PEMBINA",
        r"PRESIDEN",
        r"PRESIDENT",
        r"CHIEF",
        r"KOORDINATOR",
        r"COORDINATOR",
        r"DEWAN",
    ]
    association = r"(?:" + "|".join(association_patterns) + r")"
    signer = r"(?:" + "|".join(signer_patterns) + r")"

    # Signature phrases normally put signer role close to organization name, but OCR
    # order can be swapped, so check both directions.
    if re.search(signer + r".{0,90}" + association, upper_text, flags=re.DOTALL):
        return True
    if re.search(association + r".{0,90}" + signer, upper_text, flags=re.DOTALL):
        return True

    # Some English certificates put only "President of Student Association" under the signature.
    if "PRESIDENT OF STUDENT ASSOCIATION" in upper_text or "CHIEF EXECUTIVE" in upper_text and re.search(association, upper_text):
        return True
    return False


def map_jabatan(raw_role: str | None) -> str | None:
    if not raw_role:
        return None
    role = raw_role.upper()
    if "COMMITTEE" in role or "PANITIA" in role:
        return "Panitia"
    if "PARTICIPANT" in role or "PESERTA" in role or "PARTISIPASI" in role:
        return "Peserta"
    if "WAKIL" in role and "KETUA" in role:
        return "Wakil Ketua"
    if any(k in role for k in ("KETUA DIVISI", "KETUA BIDANG", "KETUA SEKSI", "KETUA DEPARTEMEN", "KEPALA", "MENTERI", "KOORDINATOR", "MINISTER", "SUPERVISOR", "BENDAHARA", "BPH", "PENGURUS INTI")):
        return "Pengurus Inti Lain"
    if "KETUA" in role:
        return "Ketua"
    if "SEKRETARIS" in role:
        return "Sekretaris"
    if "ANGGOTA" in role:
        return "Anggota Pengurus"
    return raw_role.title()


def map_jenis_penyelenggara(upper_text: str, tingkat: str | None = None, organizer: str | None = None) -> str:
    tingkat = tingkat or ""
    org_upper = (organizer or "").upper()
    search_text = f"{org_upper} {upper_text}".strip()

    if any(contains_keyword(search_text, keyword) for keyword in PTS_KEYWORDS) or any(
        k in search_text for k in [
            "TELKOM UNIVERSITY", "ITTP", "INSTITUT TEKNOLOGI TELKOM",
            "PELITA HARAPAN", "SATYA WACANA", "UKSW", "UNISBA", "ISLAM BANDUNG",
            "UNISKA", "ISLAM KALIMANTAN", "UNIMUS", "POLITEKNIK CALTEX RIAU", "CALTEX"
        ]
    ):
        return "PTS di Indonesia"

    if "KEMENTERIAN" in org_upper and "BEM" not in org_upper and "FAKULTAS" not in org_upper and "UNIVERSITAS" not in org_upper:
        return "Kementerian Negara"
    if ("KEMENTERIAN NEGARA" in upper_text or "KEMENTERIAN PENDIDIKAN" in upper_text or "KEMENTERIAN KOMUNIKASI" in upper_text) and "BEM" not in org_upper:
        return "Kementerian Negara"

    if tingkat in {"Fakultas", "Departemen/Program Studi", "Lainnya", "Universitas"}:
        return "PTN di Indonesia"
    if tingkat == "Internasional":
        return "PT di luar negeri"

    if any(contains_keyword(search_text, keyword) for keyword in PTN_KEYWORDS) or any(
        k in search_text for k in [
            "UNIVERSITAS AIRLANGGA", "UNIVERSITAS AIRLANGCA", "UNAIR", "AIRLANGGA",
            "IPB UNIVERSITY", "INSTITUT PERTANIAN BOGOR", "IPB",
            "SEBELAS MARET", "UNS", "HASANUDDIN", "UNHAS", "SUMATERA UTARA", "USU",
            "SRIWIJAYA", "UNSRI", "SYIAH KUALA", "USK", "NEGERI SURABAYA", "UNESA",
            "NEGERI YOGYAKARTA", "UNY", "POLITEKNIK KEUANGAN NEGARA STAN", "STAN",
            "POLSTAT STIS", "STIS", "FORKAS"
        ]
    ):
        return "PTN di Indonesia"
    if any(contains_keyword(search_text, keyword) for keyword in FOREIGN_UNIVERSITY_HINTS) and "INDONESIA" not in search_text:
        return "PT di luar negeri"
    if any(contains_keyword(search_text, keyword) for keyword in BUMN_KEYWORDS):
        return "BUMN"
    return "Lembaga/Yayasan lain"

def contains_keyword(upper_text: str, keyword: str) -> bool:
    escaped = re.escape(keyword.upper())
    if len(keyword) <= 4 or " " not in keyword:
        return bool(re.search(rf"(?<![A-Z0-9]){escaped}(?![A-Z0-9])", upper_text))
    return keyword.upper() in upper_text


def validate_with_needs_review(fields: dict[str, ExtractedValue]) -> dict[str, ExtractedValue]:
    required_fields = {
        "kelompok_kegiatan",
        "jenis_kegiatan",
        "tingkat",
        "prestasi_partisipasi_jabatan",
        "nama_kegiatan_sertifikasi",
        "waktu_mulai_pelaksanaan",
        "waktu_selesai_pelaksanaan",
        "jenis_penyelenggara",
        "penyelenggara_kegiatan",
        "nomor_bukti_fisik_nomor_sertifikasi",
    }
    for key in required_fields:
        if key not in fields or fields[key].value is None or str(fields[key].value).strip().lower() in {"", "-", "null", "none"}:
            placeholder = FALLBACK_PLACEHOLDERS.get(key)
            if placeholder:
                fields[key] = ExtractedValue(placeholder, 0.0, "placeholder")
            elif key not in fields:
                fields[key] = ExtractedValue(None, 0.0, "missing")
    return fields


def field_needs_review(field_name: str, value: str | None, confidence: float) -> bool:
    if field_name in {"tahun_akademik", "bukti_fisik"}:
        return False
    val_clean = str(value).strip().lower() if value is not None else ""
    if field_name in OPTIONAL_EMPTY_FIELDS and (
        not val_clean or val_clean in {"-", "null", "none", "tanpa tanggal"}
    ):
        return False
    if not val_clean or str(value).strip() in FALLBACK_PLACEHOLDERS.values():
        return True
    return confidence < 0.80
