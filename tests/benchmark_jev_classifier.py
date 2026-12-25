"""Benchmark klasifikasi Jev 1.16 (System One) untuk tingkat, jenis penyelenggara,
dan field taksonomi AUCC.

Jev adalah model keputusan (bukan chat/generative). Benchmark ini mengukur field
enum pada Ground_Truth_Unified_AUCC.csv (N=104). Tidak ada perubahan kode produksi;
output disimpan di folder eksperimen immutable.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import re
import statistics
import sys
import time
import urllib.error
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parent.parent
BACKEND_DIR = REPO_ROOT / "backend"
for p in (str(REPO_ROOT), str(BACKEND_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from app.master_data import (
    KHP_ACTIVITY_MASTER,
    KHP_LEVEL_MASTER,
    KHP_MASTER_OPTIONS,
    KHP_ROLE_MASTER,
)
from app.services.aucc_catalog import get_default_aucc_catalog
from app.services.combined_extractor import apply_combined_v4_2
from app.services.field_extractor import extract_certificate_fields
from app.services.form_mapper import map_fields_to_form
from app.services.khp_master_staging import lookup_kegiatan_2, resolve_khp_master_fields
from app.services.tingkat_router import route_tingkat_trace

EXP_ID = "EXP-JEV-CLASSIFIER-001"
DEFAULT_GT = REPO_ROOT / "Ground_Truth_Unified_AUCC.csv"
DEFAULT_RAW_DIR = REPO_ROOT / "docs/experiments/EXP-ALL6F-PROMPT-001/raw_texts"
DEFAULT_OUT_DIR = REPO_ROOT / "docs/experiments" / EXP_ID
DEFAULT_BASELINE_METRICS = REPO_ROOT / "docs/experiments/EXP-ALL6F-PROMPT-007/metrics.json"
DEFAULT_URL = "https://opencode.ai/inference/go/systemone/v1/systemone"
USER_AGENT = "certificate-autofill-benchmark/1.0"

TINGKAT_LABELS = (
    "Internasional",
    "Nasional",
    "Universitas",
    "Fakultas",
    "Departemen/Program Studi",
    "Lainnya",
)
JENIS_LABELS = (
    "PTN di Indonesia",
    "PTS di Indonesia",
    "PT di luar negeri",
    "Kementerian Negara",
    "BUMN",
    "Lembaga/Yayasan lain",
)
AUCC_ACTIVITY_LABELS = tuple(label for _, label, _ in KHP_ACTIVITY_MASTER)
AUCC_ROLE_LABELS = tuple(label for _, label in KHP_ROLE_MASTER)
AUCC_GROUP_LABEL_BY_ID = {
    int(option["id"]): str(option["label"])
    for option in KHP_MASTER_OPTIONS["kelompok_kegiatan"]
}
AUCC_GROUP_BY_ACTIVITY = {
    label: AUCC_GROUP_LABEL_BY_ID.get(int(group_id))
    for _, label, group_id in KHP_ACTIVITY_MASTER
}
AUCC_ACTIVITY_ID_BY_LABEL = {
    label: int(activity_id) for activity_id, label, _ in KHP_ACTIVITY_MASTER
}
AUCC_ROLE_ID_BY_LABEL = {
    label: int(role_id) for role_id, label in KHP_ROLE_MASTER
}
AUCC_LEVEL_ID_BY_LABEL = {
    label: int(level_id) for level_id, label in KHP_LEVEL_MASTER
}
ANSWER_LABELS = {
    "tingkat": TINGKAT_LABELS,
    "jenis_penyelenggara": JENIS_LABELS,
    "jenis_kegiatan": AUCC_ACTIVITY_LABELS,
    "prestasi_partisipasi_jabatan": AUCC_ROLE_LABELS,
}
AUCC_ACTIVITY_CRITERIA = {
    label: f"{label} (kelompok: {AUCC_GROUP_BY_ACTIVITY[label]})"
    for label in AUCC_ACTIVITY_LABELS
}
AUCC_ROLE_CRITERIA = {label: label for label in AUCC_ROLE_LABELS}

TINGKAT_CRITERIA = {
    "Internasional": "Konferensi/symposium/event berskala global atau lintas negara.",
    "Nasional": "Lomba/kompetisi/hackathon/seminar/CFP/event terbuka untuk mahasiswa umum lintas perguruan tinggi atau berskala nasional, meskipun diselenggarakan BEM Fakultas atau HIMA.",
    "Universitas": "Kegiatan internal kemahasiswaan/organisasi tingkat universitas: Rektorat, BEM Universitas, Direktorat Kemahasiswaan Universitas.",
    "Fakultas": "Kegiatan internal atau kepengurusan/raker/kepanitiaan BEM Fakultas atau ormawa fakultas.",
    "Departemen/Program Studi": "Kegiatan internal atau kepengurusan/raker/kepanitiaan Himpunan Mahasiswa (HIMA) Program Studi/Departemen.",
    "Lainnya": "UKM/BSO, atau bukti tidak cukup untuk memastikan cakupan.",
}
JENIS_CRITERIA = {
    "PTN di Indonesia": "Perguruan Tinggi Negeri di Indonesia termasuk fakultas, departemen, prodi, BEM, HIMA, UKM di bawahnya (UNAIR, UI, UGM, ITB, ITS, UB, IPB, UNS, UNHAS, USU, UNSRI, USK, UNESA, UNY, STAN, STIS, dll).",
    "PTS di Indonesia": "Perguruan Tinggi Swasta di Indonesia termasuk unit di bawahnya (Telkom University, Unisba, Uniska, UPH, UKSW, UNIMUS, Politeknik Caltex Riau, dll).",
    "PT di luar negeri": "Perguruan tinggi atau universitas di luar wilayah Indonesia.",
    "Kementerian Negara": "Kementerian atau Lembaga Pemerintah Non-Kementerian (LPNK) resmi Republik Indonesia.",
    "BUMN": "Badan Usaha Milik Negara Republik Indonesia (Pertamina, PLN, Bank Mandiri, Telkom, BRI, dll).",
    "Lembaga/Yayasan lain": "Organisasi nirlaba, yayasan, asosiasi profesi luar kampus, startup, platform edukasi, atau komunitas swasta.",
}

QUESTIONS = {
    "tingkat": {
        "type": "choice",
        "instructions": (
            "Pilih tepat satu tingkat kegiatan KHP yang paling sesuai dengan bukti pada state. "
            "Cakupan sasaran peserta (nasional/internasional) lebih utama daripada jenjang penyelenggara."
        ),
        "criteria": TINGKAT_CRITERIA,
    },
    "jenis_penyelenggara": {
        "type": "choice",
        "instructions": (
            "Pilih tepat satu jenis penyelenggara resmi yang paling sesuai dengan bukti pada state. "
            "Jangan memakai nama penerima sertifikat atau nama orang perorangan."
        ),
        "criteria": JENIS_CRITERIA,
    },
}

STRICT_TINGKAT_CRITERIA = {
    "Internasional": "Konferensi/simposium/event berskala global atau lintas negara (international/global).",
    "Nasional": "Lomba/kompetisi/hackathon/seminar/CFP/event terbuka untuk mahasiswa umum lintas perguruan tinggi atau berskala nasional, meskipun diselenggarakan BEM Fakultas atau HIMA.",
    "Universitas": "Rektorat, BEM Universitas, Direktorat Kemahasiswaan Universitas, PKKMB universitas, atau kegiatan internal tingkat universitas.",
    "Fakultas": "BEM Fakultas, ormawa fakultas, raker/kepengurusan/kepanitiaan tingkat fakultas, atau kegiatan internal fakultas.",
    "Departemen/Program Studi": "Himpunan Mahasiswa (HIMA), program studi, departemen, raker/kepengurusan/kepanitiaan tingkat prodi/departemen.",
    "Lainnya": "HANYA UKM/BSO yang disebut eksplisit, atau kegiatan yang bukan kegiatan kemahasiswaan kampus.",
}

STRICT_TINGKAT_INSTRUCTIONS = (
    "Pilih tepat satu tingkat kegiatan KHP. Ikuti hierarki bukti berikut secara ketat: "
    "(1) jika teks menyebut kegiatan terbuka lintas kampus, lomba/kompetisi/seminar nasional, atau kata 'nasional'/'national' -> Nasional; "
    "(2) jika menyebut international/global/lintas negara -> Internasional; "
    "(3) jika menyebut BEM Universitas, Rektorat, Direktorat Kemahasiswaan, PKKMB universitas, atau kegiatan internal universitas -> Universitas; "
    "(4) jika menyebut BEM Fakultas, ormawa fakultas, atau kegiatan internal fakultas -> Fakultas; "
    "(5) jika menyebut HIMA, program studi, atau departemen -> Departemen/Program Studi; "
    "(6) pilih Lainnya HANYA jika teks menyebut UKM/BSO secara eksplisit atau kegiatan sama sekali bukan kegiatan kemahasiswaan. "
    "JANGAN memilih Lainnya hanya karena bukti tidak lengkap atau ambigu; pilih jenjang kampus tertinggi yang paling mungkin dari bukti yang ada."
)

QUESTIONS_STRICT = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_TINGKAT_INSTRUCTIONS,
        "criteria": STRICT_TINGKAT_CRITERIA,
    },
    "jenis_penyelenggara": QUESTIONS["jenis_penyelenggara"],
}

PREDICATE_LABEL_KEYS = {
    "Internasional": "is_internasional",
    "Nasional": "is_nasional",
    "Universitas": "is_universitas",
    "Fakultas": "is_fakultas",
    "Departemen/Program Studi": "is_prodi",
    "Lainnya": "is_ukm",
}
PREDICATE_QUESTIONS = {
    "is_internasional": {
        "type": "noul",
        "instructions": "Apakah kegiatan ini berskala internasional/global/lintas negara?",
    },
    "is_nasional": {
        "type": "noul",
        "instructions": (
            "Apakah kegiatan ini lomba/kompetisi/hackathon/seminar/CFP/event terbuka untuk mahasiswa umum lintas perguruan tinggi, "
            "atau teks menyebut 'nasional'/'national'? Termasuk meskipun diselenggarakan BEM Fakultas atau HIMA."
        ),
    },
    "is_universitas": {
        "type": "noul",
        "instructions": "Apakah penyelenggara/kegiatan ini tingkat universitas (Rektorat, BEM Universitas, Direktorat Kemahasiswaan, PKKMB universitas, atau kegiatan internal universitas)?",
    },
    "is_fakultas": {
        "type": "noul",
        "instructions": "Apakah penyelenggara/kegiatan ini tingkat fakultas (BEM Fakultas, ormawa fakultas, raker/kepengurusan/kepanitiaan fakultas)?",
    },
    "is_prodi": {
        "type": "noul",
        "instructions": "Apakah penyelenggara/kegiatan ini tingkat departemen/program studi (HIMA, program studi, departemen)?",
    },
    "is_ukm": {
        "type": "noul",
        "instructions": "Apakah penyelenggara kegiatan adalah UKM/BSO yang disebut eksplisit?",
    },
    "jenis_penyelenggara": QUESTIONS["jenis_penyelenggara"],
}

STRICT_V2_CRITERIA = {
    "Internasional": "Konferensi/simposium/event berskala global atau lintas negara (international/global).",
    "Nasional": "Lomba/kompetisi/hackathon/seminar/CFP/festival/event terbuka untuk mahasiswa umum lintas perguruan tinggi atau berskala nasional (termasuk nama acara Competition/Fest/Event/Olimpiade), meskipun diselenggarakan BEM Fakultas atau HIMA/prodi.",
    "Universitas": "Rektorat, BEM Universitas, Direktorat Kemahasiswaan, PKKMB universitas, unit universitas (perpustakaan/direktorat), atau sertifikat magang/pelatihan UKM yang diterbitkan oleh Universitas/Direktur Kemahasiswaan.",
    "Fakultas": "BEM Fakultas, ormawa fakultas, raker/kepengurusan/kepanitiaan internal tingkat fakultas.",
    "Departemen/Program Studi": "Kepengurusan/raker/panitia internal HIMA/prodi/departemen; JANGAN pilih ini jika acaranya lomba/kompetisi/festival terbuka (itu Nasional).",
    "Lainnya": "HANYA kegiatan dari lembaga/komunitas eksternal non-kampus (mis. webinar platform swasta) atau kegiatan bukan kemahasiswaan; JANGAN memakai Lainnya untuk UKM/BSO.",
}
STRICT_V2_INSTRUCTIONS = (
    "Pilih tepat satu tingkat kegiatan KHP. Terapkan urutan aturan berikut: "
    "(1) international/global/lintas negara -> Internasional; "
    "(2) lomba/kompetisi/hackathon/seminar/CFP/festival/event terbuka, nama acara mengandung Competition/Fest/Event/Olimpiade, atau kata nasional/national -> Nasional, MESKIPUN diselenggarakan BEM Fakultas atau HIMA/prodi; "
    "kecuali kegiatan internal kepengurusan/raker/panitia yang tidak berupa lomba/event terbuka; "
    "(3) Rektorat/BEM Universitas/Direktorat Kemahasiswaan/PKKMB universitas/perpustakaan universitas, atau sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan -> Universitas; "
    "(4) BEM Fakultas/ormawa fakultas/raker atau kepanitiaan internal fakultas -> Fakultas; "
    "(5) kepengurusan/raker/panitia internal HIMA/prodi/departemen -> Departemen/Program Studi; "
    "(6) Lainnya HANYA untuk kegiatan lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan. "
    "JANGAN memilih Lainnya untuk UKM/BSO, dan JANGAN memilih Lainnya hanya karena bukti tidak lengkap."
)
QUESTIONS_STRICT_V2 = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_V2_INSTRUCTIONS,
        "criteria": STRICT_V2_CRITERIA,
    },
    "jenis_penyelenggara": QUESTIONS["jenis_penyelenggara"],
}

STRICT_V3_CRITERIA = {
    "Internasional": "Konferensi/simposium/event berskala global atau lintas negara (international/global).",
    "Nasional": "Lomba/kompetisi/hackathon/festival/olimpiade/fair/data competition/event terbuka lintas perguruan tinggi, atau teks menyebut nasional/national. JANGAN memasukkan seminar/webinar/guest lecture/workshop/pelatihan internal ke Nasional.",
    "Universitas": "Rektorat, BEM Universitas, Direktorat Kemahasiswaan, PKKMB universitas, unit universitas (perpustakaan/direktorat), atau sertifikat magang/pelatihan UKM yang diterbitkan oleh Universitas/Direktur Kemahasiswaan.",
    "Fakultas": "BEM Fakultas, ormawa fakultas, raker/kepengurusan/kepanitiaan internal fakultas, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan BEM Fakultas atau ormawa fakultas.",
    "Departemen/Program Studi": "Kepengurusan/raker/panitia internal HIMA/prodi/departemen, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan HIMA/prodi/departemen; JANGAN pilih ini jika acaranya lomba/kompetisi/festival terbuka (itu Nasional).",
    "Lainnya": "HANYA kegiatan dari lembaga/komunitas eksternal non-kampus (mis. webinar platform swasta) atau kegiatan bukan kemahasiswaan; JANGAN memakai Lainnya untuk UKM/BSO.",
}
STRICT_V3_INSTRUCTIONS = (
    "Pilih tepat satu tingkat kegiatan KHP. Terapkan urutan aturan berikut: "
    "(1) international/global/lintas negara -> Internasional; "
    "(2) lomba/kompetisi/hackathon/festival/olimpiade/fair/data competition/event terbuka lintas perguruan tinggi, nama acara mengandung Competition/Fest/Event/Olimpiade, atau kata nasional/national -> Nasional, MESKIPUN diselenggarakan BEM Fakultas atau HIMA/prodi; "
    "(3) seminar/webinar/guest lecture/workshop/pelatihan internal: jika diselenggarakan BEM Fakultas atau ormawa fakultas -> Fakultas; jika diselenggarakan HIMA/prodi/departemen -> Departemen/Program Studi; JANGAN masukkan ke Nasional; "
    "(4) Rektorat/BEM Universitas/Direktorat Kemahasiswaan/PKKMB universitas/perpustakaan universitas, atau sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan -> Universitas; "
    "(5) BEM Fakultas/ormawa fakultas/raker atau kepanitiaan internal fakultas -> Fakultas; "
    "(6) kepengurusan/raker/panitia internal HIMA/prodi/departemen -> Departemen/Program Studi; "
    "(7) Lainnya HANYA untuk kegiatan lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan. "
    "JANGAN memilih Lainnya untuk UKM/BSO, dan JANGAN memilih Lainnya hanya karena bukti tidak lengkap."
)
QUESTIONS_STRICT_V3 = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_V3_INSTRUCTIONS,
        "criteria": STRICT_V3_CRITERIA,
    },
    "jenis_penyelenggara": QUESTIONS["jenis_penyelenggara"],
}

STRICT_V4_CRITERIA = {
    "Internasional": "Hanya jika teks menyebut acara/kompetisi/konferensi berskala internasional/global/lintas negara (mis. 'international', 'global competition', peserta lintas negara). Kata 'global' yang hanya bagian tema/deskripsi tidak cukup.",
    "Nasional": "Kegiatan terbuka lintas perguruan tinggi/berskala nasional: lomba/kompetisi/hackathon/olimpiade/fair/data competition/festival terbuka, nama acara mengandung Competition/Fest/Olympiad/Event, teks menyebut nasional/national, atau program/campaign/kepemimpinan nasional yang diselenggarakan lembaga/yayasan/komunitas eksternal (mis. AIESEC, Literasi Psikologi Indonesia). Pengecualian: kompetisi internal kampus yang pesertanya hanya mahasiswa kampus itu dan diselenggarakan Rektorat/Direktur Kemahasiswaan/BEM Universitas/Universitas -> Universitas; kompetisi internal fakultas/BSO fakultas -> Fakultas.",
    "Universitas": "Rektorat, BEM Universitas, Direktorat Kemahasiswaan, PKKMB universitas, perpustakaan/unit universitas, sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan, atau kompetisi internal tingkat universitas yang diselenggarakan Universitas/Direktur Kemahasiswaan (mis. KIM Universitas).",
    "Fakultas": "BEM Fakultas, ormawa fakultas, BSO fakultas, raker/kepengurusan/kepanitiaan internal fakultas, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan BEM Fakultas/ormawa fakultas/BSO fakultas.",
    "Departemen/Program Studi": "Kepengurusan/raker/panitia internal HIMA/prodi/departemen, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan HIMA/prodi/departemen; JANGAN pilih ini jika acaranya lomba/kompetisi/festival terbuka (itu Nasional).",
    "Lainnya": "HANYA jika tidak ada bukti kampus sama sekali (tidak ada nama universitas/fakultas/prodi/BEM/HIMA/UKM/kampus) dan kegiatan berasal dari lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan, mis. webinar/pelatihan lokal platform swasta. JANGAN memakai Lainnya untuk UKM/BSO kampus atau kegiatan kampus.",
}
STRICT_V4_INSTRUCTIONS = (
    "Pilih tepat satu tingkat kegiatan KHP berdasarkan bukti verbatim pada state; jangan mengarang bukti. Terapkan urutan aturan berikut: "
    "(1) Internasional hanya jika teks menyebut acara/kompetisi/konferensi berskala internasional/global/lintas negara; kata 'global' yang hanya bagian tema tidak cukup; "
    "(2) Nasional jika kegiatan terbuka lintas perguruan tinggi/berskala nasional: lomba/kompetisi/hackathon/olimpiade/fair/data competition/festival terbuka, nama acara mengandung Competition/Fest/Olympiad/Event, teks menyebut nasional/national, atau program/campaign/kepemimpinan nasional oleh lembaga/yayasan/komunitas eksternal (mis. AIESEC, Literasi Psikologi Indonesia). PENGECUALIAN: kompetisi internal kampus yang pesertanya hanya mahasiswa kampus itu dan diselenggarakan Rektorat/Direktur Kemahasiswaan/BEM Universitas/Universitas -> Universitas; kompetisi internal fakultas/BSO fakultas -> Fakultas. "
    "(3) Jika peran pada sertifikat adalah PANITIA/KEPENGURUSAN/RAKER internal (bukan peserta/juara), tentukan tingkat dari penyelenggara: BEM Fakultas/ormawa fakultas/BSO fakultas/Fakultas -> Fakultas; HIMA/prodi/departemen -> Departemen/Program Studi; Rektorat/BEM Universitas/Direktorat/PKKMB universitas/unit universitas/UKM universitas -> Universitas. Jangan memakai kata Fest/Competition untuk menaikkan panitia internal ke Nasional. "
    "(4) Universitas: Rektorat/BEM Universitas/Direktorat Kemahasiswaan/PKKMB universitas/perpustakaan/unit universitas, sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan, atau kompetisi internal tingkat universitas yang diselenggarakan Universitas/Direktur Kemahasiswaan (mis. KIM Universitas); "
    "(5) Fakultas: BEM Fakultas/ormawa fakultas/BSO fakultas/raker/kepanitiaan internal fakultas, atau seminar/webinar/guest lecture/workshop/pelatihan internal yang diselenggarakan BEM Fakultas/ormawa fakultas/BSO fakultas; "
    "(6) Departemen/Program Studi: kepengurusan/raker/panitia internal HIMA/prodi/departemen, atau seminar/webinar/guest lecture/workshop/pelatihan internal yang diselenggarakan HIMA/prodi/departemen; "
    "(7) Lainnya HANYA jika tidak ada bukti kampus sama sekali dan kegiatan berasal dari lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan, mis. webinar/pelatihan lokal platform swasta. JANGAN memilih Lainnya untuk UKM/BSO kampus atau kegiatan kampus; jika ada nama kampus tetapi bukti skala tidak jelas, pilih jenjang kampus yang paling didukung bukti."
)
JENIS_V4_CRITERIA = {
    "PTN di Indonesia": "Perguruan Tinggi Negeri di Indonesia termasuk fakultas, departemen, prodi, BEM, HIMA, UKM di bawahnya. Singkatan/nama kampus negeri yang eksplisit (UNAIR, UI, UGM, ITB, IPB, ITS, UB, UNS, UNHAS, USU, UNY, UNESA, UNDIP, UNPAD, UNNES, UNSRI, USK, STAN, STIS, Politeknik Negeri, Universitas Negeri) atau prodi/fakultas di bawahnya -> PTN.",
    "PTS di Indonesia": "Perguruan Tinggi Swasta di Indonesia termasuk unit di bawahnya (Telkom University, Unisba, Uniska, UPH, UKSW, UNIMUS, Politeknik Caltex Riau, dll).",
    "PT di luar negeri": "Perguruan tinggi atau universitas di luar wilayah Indonesia.",
    "Kementerian Negara": "Kementerian atau Lembaga Pemerintah Non-Kementerian (LPNK) resmi Republik Indonesia.",
    "BUMN": "Badan Usaha Milik Negara Republik Indonesia (Pertamina, PLN, Bank Mandiri, Telkom, BRI, dll).",
    "Lembaga/Yayasan lain": "Organisasi nirlaba, yayasan, asosiasi profesi luar kampus, startup, platform edukasi, atau komunitas swasta. Gunakan hanya jika penyelenggara jelas bukan kampus/kementerian/BUMN; jangan memilih ini hanya karena singkatan kampus tidak dikenal.",
}
JENIS_V4_INSTRUCTIONS = (
    "Pilih tepat satu jenis penyelenggara resmi berdasarkan bukti pada state. Jangan memakai nama penerima sertifikat atau nama orang perorangan. "
    "Prioritas: (1) Kementerian/LPNK -> Kementerian Negara; (2) BUMN -> BUMN; "
    "(3) kampus: cari nama universitas/institut/politeknik/fakultas/prodi. Jika ada bukti kampus negeri atau singkatan kampus negeri (UNAIR, UI, UGM, ITB, IPB, ITS, UB, UNS, UNHAS, USU, UNY, UNESA, UNDIP, UNPAD, UNNES, UNSRI, USK, STAN, STIS, Politeknik Negeri, Universitas Negeri) -> PTN di Indonesia; jika kampus swasta dikenal atau teks menyebut swasta -> PTS di Indonesia; jika kampus luar negeri -> PT di luar negeri. "
    "(4) Lembaga/Yayasan lain hanya jika tidak ada bukti kampus/kementerian/BUMN. Jangan menebak PTS hanya karena nama prodi/fakultas tidak dikenal."
)
QUESTIONS_STRICT_V4 = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_V4_INSTRUCTIONS,
        "criteria": STRICT_V4_CRITERIA,
    },
    "jenis_penyelenggara": {
        "type": "choice",
        "instructions": JENIS_V4_INSTRUCTIONS,
        "criteria": JENIS_V4_CRITERIA,
    },
}

STRICT_V5_CRITERIA = {
    "Internasional": "Konferensi/simposium/event berskala global atau lintas negara (international/global).",
    "Nasional": "Lomba/kompetisi/hackathon/festival/olimpiade/fair/data competition/event terbuka lintas perguruan tinggi, nama acara mengandung Competition/Fest/Event/Olimpiade yang terbuka untuk peserta umum/lintas kampus, teks menyebut nasional/national, atau program/campaign/kepemimpinan nasional oleh lembaga/yayasan/komunitas eksternal (mis. AIESEC, Literasi Psikologi Indonesia). JANGAN memasukkan seminar/webinar/guest lecture/workshop/pelatihan internal ke Nasional. KECUALI kompetisi internal universitas yang pesertanya hanya mahasiswa universitas itu dan diselenggarakan Universitas/Direktur Kemahasiswaan (mis. KIM Universitas) -> Universitas; fest/competition internal fakultas yang hanya untuk panitia/kepanitiaan internal fakultas tanpa bukti terbuka untuk peserta umum/lintas kampus -> Fakultas.",
    "Universitas": "Rektorat, BEM Universitas, Direktorat Kemahasiswaan, PKKMB universitas, unit universitas (perpustakaan/direktorat), sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan, atau kompetisi internal tingkat universitas yang diselenggarakan Universitas/Direktur Kemahasiswaan (mis. KIM Universitas).",
    "Fakultas": "BEM Fakultas, ormawa fakultas, BSO fakultas, raker/kepengurusan/kepanitiaan internal fakultas, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan BEM Fakultas/ormawa fakultas/BSO fakultas.",
    "Departemen/Program Studi": "Kepengurusan/raker/panitia internal HIMA/prodi/departemen, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan HIMA/prodi/departemen; JANGAN pilih ini jika acaranya lomba/kompetisi/festival terbuka (itu Nasional).",
    "Lainnya": "HANYA jika tidak ada bukti kampus sama sekali (tidak ada nama universitas/fakultas/prodi/BEM/HIMA/UKM/kampus) dan kegiatan berasal dari lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan, mis. webinar/pelatihan lokal platform swasta; JANGAN memakai Lainnya untuk UKM/BSO kampus atau kegiatan kampus.",
}
STRICT_V5_INSTRUCTIONS = (
    "Pilih tepat satu tingkat kegiatan KHP. Terapkan urutan aturan berikut: "
    "(1) international/global/lintas negara -> Internasional; "
    "(2) lomba/kompetisi/hackathon/festival/olimpiade/fair/data competition/event terbuka lintas perguruan tinggi, nama acara mengandung Competition/Fest/Event/Olimpiade yang terbuka untuk peserta umum/lintas kampus, atau kata nasional/national -> Nasional, MESKIPUN diselenggarakan BEM Fakultas atau HIMA/prodi; "
    "KECUALI: (a) kompetisi internal universitas yang pesertanya hanya mahasiswa universitas itu dan diselenggarakan Universitas/Direktur Kemahasiswaan (mis. KIM Universitas) -> Universitas; (b) fest/competition internal fakultas yang hanya untuk panitia/kepanitiaan internal fakultas tanpa bukti terbuka untuk peserta umum/lintas kampus -> Fakultas; (c) program/campaign/kepemimpinan nasional yang diselenggarakan lembaga/yayasan/komunitas eksternal (mis. AIESEC, Literasi Psikologi Indonesia) tetap -> Nasional; "
    "(3) seminar/webinar/guest lecture/workshop/pelatihan internal: jika diselenggarakan BEM Fakultas atau ormawa fakultas -> Fakultas; jika diselenggarakan HIMA/prodi/departemen -> Departemen/Program Studi; JANGAN masukkan ke Nasional; "
    "(4) Rektorat/BEM Universitas/Direktorat Kemahasiswaan/PKKMB universitas/perpustakaan universitas, atau sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan -> Universitas; "
    "(5) BEM Fakultas/ormawa fakultas/BSO fakultas/raker atau kepanitiaan internal fakultas -> Fakultas; "
    "(6) kepengurusan/raker/panitia internal HIMA/prodi/departemen -> Departemen/Program Studi; "
    "(7) Lainnya HANYA jika tidak ada bukti kampus sama sekali dan kegiatan berasal dari lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan. JANGAN memilih Lainnya untuk UKM/BSO kampus atau kegiatan kampus; jika ada nama kampus tetapi bukti skala tidak jelas, pilih jenjang kampus yang paling didukung bukti."
)
QUESTIONS_STRICT_V5 = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_V5_INSTRUCTIONS,
        "criteria": STRICT_V5_CRITERIA,
    },
    "jenis_penyelenggara": QUESTIONS["jenis_penyelenggara"],
}

STRICT_V6_CRITERIA = {
    "Internasional": "Konferensi/simposium/event berskala global atau lintas negara (international/global).",
    "Nasional": "Lomba/kompetisi/hackathon/festival/olimpiade/fair/data competition/event terbuka lintas perguruan tinggi, nama acara mengandung Competition/Fest/Event/Olimpiade, atau teks menyebut nasional/national, atau program/campaign/kepemimpinan nasional oleh lembaga/yayasan/komunitas eksternal (mis. AIESEC, Literasi Psikologi Indonesia). JANGAN memasukkan seminar/webinar/guest lecture/workshop/pelatihan internal ke Nasional. KECUALI: kompetisi internal universitas yang pesertanya hanya mahasiswa universitas itu dan diselenggarakan Universitas/Direktur Kemahasiswaan (mis. KIM Universitas) -> Universitas; fest/competition internal fakultas yang hanya untuk panitia/kepanitiaan internal fakultas tanpa bukti terbuka untuk peserta umum/lintas kampus -> Fakultas.",
    "Universitas": "Rektorat, BEM Universitas, Direktorat Kemahasiswaan, PKKMB universitas, unit universitas (perpustakaan/direktorat), sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan, atau kompetisi internal tingkat universitas yang diselenggarakan Universitas/Direktur Kemahasiswaan (mis. KIM Universitas).",
    "Fakultas": "BEM Fakultas, ormawa fakultas, BSO fakultas, raker/kepengurusan/kepanitiaan internal fakultas, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan BEM Fakultas/ormawa fakultas/BSO fakultas.",
    "Departemen/Program Studi": "Kepengurusan/raker/panitia internal HIMA/prodi/departemen, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan HIMA/prodi/departemen; JANGAN pilih ini jika acaranya lomba/kompetisi/festival terbuka (itu Nasional).",
    "Lainnya": "HANYA jika tidak ada bukti kampus sama sekali (tidak ada nama universitas/fakultas/prodi/BEM/HIMA/UKM/kampus) dan kegiatan berasal dari lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan, mis. webinar/pelatihan lokal platform swasta; JANGAN memakai Lainnya untuk UKM/BSO kampus atau kegiatan kampus.",
}
STRICT_V6_INSTRUCTIONS = (
    "Pilih tepat satu tingkat kegiatan KHP. Terapkan urutan aturan berikut: "
    "(1) international/global/lintas negara -> Internasional; "
    "(2) lomba/kompetisi/hackathon/festival/olimpiade/fair/data competition/event terbuka lintas perguruan tinggi, nama acara mengandung Competition/Fest/Event/Olimpiade, atau kata nasional/national -> Nasional, MESKIPUN diselenggarakan BEM Fakultas atau HIMA/prodi; "
    "KECUALI: (a) kompetisi internal universitas yang pesertanya hanya mahasiswa universitas itu dan diselenggarakan Universitas/Direktur Kemahasiswaan (mis. KIM Universitas) -> Universitas; (b) fest/competition internal fakultas yang hanya untuk panitia/kepanitiaan internal fakultas tanpa bukti terbuka untuk peserta umum/lintas kampus -> Fakultas; (c) program/campaign/kepemimpinan nasional yang diselenggarakan lembaga/yayasan/komunitas eksternal (mis. AIESEC, Literasi Psikologi Indonesia) -> Nasional; "
    "(3) seminar/webinar/guest lecture/workshop/pelatihan internal: jika diselenggarakan BEM Fakultas atau ormawa fakultas -> Fakultas; jika diselenggarakan HIMA/prodi/departemen -> Departemen/Program Studi; JANGAN masukkan ke Nasional; "
    "(4) Rektorat/BEM Universitas/Direktorat Kemahasiswaan/PKKMB universitas/perpustakaan universitas, atau sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan -> Universitas; "
    "(5) BEM Fakultas/ormawa fakultas/BSO fakultas/raker atau kepanitiaan internal fakultas -> Fakultas; "
    "(6) kepengurusan/raker/panitia internal HIMA/prodi/departemen -> Departemen/Program Studi; "
    "(7) Lainnya HANYA jika tidak ada bukti kampus sama sekali dan kegiatan berasal dari lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan. JANGAN memilih Lainnya untuk UKM/BSO kampus atau kegiatan kampus; jika ada nama kampus tetapi bukti skala tidak jelas, pilih jenjang kampus yang paling didukung bukti."
)
QUESTIONS_STRICT_V6 = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_V6_INSTRUCTIONS,
        "criteria": STRICT_V6_CRITERIA,
    },
    "jenis_penyelenggara": QUESTIONS["jenis_penyelenggara"],
}

STRICT_V7_CRITERIA = {
    "Internasional": "Konferensi/simposium/event berskala global atau lintas negara, dibuktikan oleh teks eksplisit international/global/lintas negara.",
    "Nasional": "Lomba/kompetisi/hackathon/festival/olimpiade/fair/data competition/event terbuka lintas perguruan tinggi, nama acara mengandung Competition/Fest/Event/Olimpiade, atau teks menyebut nasional/national; termasuk program/campaign/kepemimpinan berskala nasional yang diselenggarakan organisasi eksternal non-kampus. JANGAN memasukkan seminar/webinar/guest lecture/workshop/pelatihan internal ke Nasional.",
    "Universitas": "Rektorat, BEM Universitas, Direktorat Kemahasiswaan, PKKMB universitas, unit universitas, sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan, atau kompetisi internal yang diselenggarakan unit universitas.",
    "Fakultas": "BEM Fakultas, ormawa fakultas, BSO fakultas, raker/kepengurusan/kepanitiaan internal fakultas, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan unit fakultas.",
    "Departemen/Program Studi": "Kepengurusan/raker/panitia internal HIMA/prodi/departemen, termasuk seminar/webinar/guest lecture/workshop/pelatihan yang diselenggarakan HIMA/prodi/departemen; JANGAN pilih ini jika acaranya lomba/kompetisi/festival terbuka (itu Nasional).",
    "Lainnya": "HANYA jika tidak ada bukti kampus sama sekali (tidak ada nama universitas/fakultas/prodi/BEM/HIMA/UKM/kampus) dan kegiatan berasal dari lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan; JANGAN memakai Lainnya untuk UKM/BSO kampus atau kegiatan kampus.",
}
STRICT_V7_INSTRUCTIONS = (
    "Pilih tepat satu tingkat kegiatan KHP. Nilai bukti secara berurutan; bukti eksplisit mengalahkan asumsi dari nama acara. "
    "(1) Teks eksplisit international/global/lintas negara -> Internasional. "
    "(2) Teks eksplisit nasional/national, atau lomba/kompetisi/hackathon/festival/olimpiade/fair/data competition/event terbuka lintas perguruan tinggi, atau nama acara mengandung Competition/Fest/Event/Olimpiade -> Nasional, MESKIPUN diselenggarakan BEM Fakultas atau HIMA/prodi. "
    "KECUALI: (a) kompetisi internal yang pesertanya hanya mahasiswa kampus itu dan diselenggarakan unit universitas -> Universitas; (b) festival/kompetisi internal fakultas yang hanya untuk kepanitiaan internal fakultas tanpa bukti peserta umum/lintas kampus -> Fakultas; (c) program/campaign/kepemimpinan berskala nasional oleh organisasi eksternal non-kampus -> Nasional. "
    "(3) Seminar/webinar/guest lecture/workshop/pelatihan internal: diselenggarakan BEM Fakultas/ormawa/BSO fakultas -> Fakultas; diselenggarakan HIMA/prodi/departemen -> Departemen/Program Studi; JANGAN masukkan ke Nasional. "
    "(4) Rektorat/BEM Universitas/Direktorat Kemahasiswaan/PKKMB universitas/unit universitas, atau sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan -> Universitas. "
    "(5) BEM Fakultas/ormawa/BSO fakultas/raker atau kepanitiaan internal fakultas -> Fakultas. "
    "(6) Kepengurusan/raker/panitia internal HIMA/prodi/departemen -> Departemen/Program Studi. "
    "(7) Lainnya HANYA jika tidak ada bukti kampus sama sekali dan kegiatan berasal dari lembaga/komunitas eksternal non-kampus atau bukan kemahasiswaan. JANGAN memilih Lainnya untuk UKM/BSO kampus atau kegiatan kampus; jika ada nama kampus tetapi bukti skala tidak jelas, pilih jenjang kampus yang paling didukung bukti dan turunkan keyakinan."
)
JENIS_V7_CRITERIA = {
    "PTN di Indonesia": "Perguruan tinggi negeri di Indonesia dan unit di bawahnya (fakultas, departemen, prodi, BEM, HIMA, UKM).",
    "PTS di Indonesia": "Perguruan tinggi swasta di Indonesia dan unit di bawahnya.",
    "PT di luar negeri": "Perguruan tinggi atau universitas di luar wilayah Indonesia.",
    "Kementerian Negara": "Kementerian atau lembaga pemerintah non-kementerian resmi Republik Indonesia.",
    "BUMN": "Badan Usaha Milik Negara Republik Indonesia.",
    "Lembaga/Yayasan lain": "Organisasi nirlaba, yayasan, asosiasi profesi luar kampus, startup, platform edukasi, atau komunitas swasta non-kampus.",
}
JENIS_V7_INSTRUCTIONS = (
    "Pilih tepat satu jenis penyelenggara resmi berdasarkan identitas penyelenggara yang eksplisit, bukan nama penerima atau nama orang. "
    "Gunakan pengetahuan umum tentang perguruan tinggi Indonesia untuk membedakan PTN dan PTS, tetapi JANGAN menebak PTS hanya karena nama kampus tidak dikenal atau terpotong; jika identitas institusi tidak jelas, pilih berdasarkan bukti terkuat dan turunkan keyakinan. "
    "Kementerian/LPNK, BUMN, PT luar negeri, dan lembaga/yayasan mengikuti definisi masing-masing."
)
QUESTIONS_STRICT_V7 = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_V7_INSTRUCTIONS,
        "criteria": STRICT_V7_CRITERIA,
    },
    "jenis_penyelenggara": {
        "type": "choice",
        "instructions": JENIS_V7_INSTRUCTIONS,
        "criteria": JENIS_V7_CRITERIA,
    },
}
STRICT_V7B_CRITERIA = {
    **STRICT_V7_CRITERIA,
    "Internasional": "Konferensi/simposium/event berskala global atau lintas negara, dibuktikan oleh teks eksplisit international/global/lintas negara, atau oleh penyelenggara/institusi/venue luar negeri.",
}
STRICT_V7B_INSTRUCTIONS = (
    STRICT_V7_INSTRUCTIONS.replace(
        "(1) Teks eksplisit international/global/lintas negara -> Internasional. ",
        "(1) Teks eksplisit international/global/lintas negara, atau penyelenggara/institusi/venue luar negeri -> Internasional. ",
    ).replace(
        "(4) Rektorat/BEM Universitas/Direktorat Kemahasiswaan/PKKMB universitas/unit universitas, atau sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan -> Universitas. ",
        "(4) Rektorat/BEM Universitas/Direktorat Kemahasiswaan/PKKMB universitas/unit universitas, atau sertifikat magang/pelatihan UKM yang diterbitkan Universitas/Direktur Kemahasiswaan -> Universitas. Jika acara adalah PKKMB universitas, pilih Universitas meskipun fakultas yang menandatangani atau menjadi panitia. ",
    )
)
QUESTIONS_STRICT_V7B = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_V7B_INSTRUCTIONS,
        "criteria": STRICT_V7B_CRITERIA,
    },
    "jenis_penyelenggara": {
        "type": "choice",
        "instructions": JENIS_V7_INSTRUCTIONS,
        "criteria": JENIS_V7_CRITERIA,
    },
}
AUCC_ACTIVITY_INSTRUCTIONS = (
    "Pilih tepat satu jenis kegiatan KHP (taksonomi AUCC) yang paling sesuai dengan bukti pada state. "
    "Gunakan isi kegiatan dan peran penerima; jangan memilih hanya berdasarkan nama penyelenggara. "
    "Prioritas: panitia/committee tanpa juara -> Panitia Dalam Suatu Kegiatan Kemahasiswaan; "
    "lomba/kompetisi dengan juara/finalis -> Memperoleh prestasi dalam Lomba Karya Tulis Ilmiah/Lingkungan Hidup/Kreativitas/Inovatif/Pemikiran Kritis/Populer/Entrepreneurship/Business Plan; "
    "lomba/kompetisi sebagai peserta -> Mengikuti Kegiatan Lomba Ilmiah; "
    "seminar/lokakarya/workshop/pameran -> Mengikuti kegiatan/forum ilmiah (seminar, lokakarya, workshop, pameran); "
    "PKKMB -> PKKMB; KKN/BBM -> KKN-BBM; pengurus/anggota organisasi -> Pengurus Organisasi/Anggota Aktif Organisasi."
)
AUCC_ROLE_INSTRUCTIONS = (
    "Pilih tepat satu peran atau capaian penerima yang paling sesuai dengan bukti pada state. "
    "Gunakan Juara I/Juara II/Juara III untuk peringkat lomba, Panitia untuk kepanitiaan, Peserta untuk partisipasi umum, "
    "dan label jabatan lain sesuai bukti tertulis."
)
QUESTIONS_STRICT_V8_AUCC = {
    **QUESTIONS_STRICT_V6,
    "jenis_kegiatan": {
        "type": "choice",
        "instructions": AUCC_ACTIVITY_INSTRUCTIONS,
        "criteria": AUCC_ACTIVITY_CRITERIA,
    },
    "prestasi_partisipasi_jabatan": {
        "type": "choice",
        "instructions": AUCC_ROLE_INSTRUCTIONS,
        "criteria": AUCC_ROLE_CRITERIA,
    },
}
# Jev only needs criteria keys to define choices; empty values avoid repeating the label.
AUCC_ACTIVITY_CRITERIA_COMPACT = {label: "" for label in AUCC_ACTIVITY_LABELS}
AUCC_ROLE_CRITERIA_COMPACT = {label: "" for label in AUCC_ROLE_LABELS}
QUESTIONS_STRICT_V8_AUCC_COMPACT = {
    **QUESTIONS_STRICT_V6,
    "jenis_kegiatan": {
        "type": "choice",
        "instructions": AUCC_ACTIVITY_INSTRUCTIONS,
        "criteria": AUCC_ACTIVITY_CRITERIA_COMPACT,
    },
    "prestasi_partisipasi_jabatan": {
        "type": "choice",
        "instructions": AUCC_ROLE_INSTRUCTIONS,
        "criteria": AUCC_ROLE_CRITERIA_COMPACT,
    },
}
QUESTIONS_STRICT_V8_AUCC_COMPACT_V2 = {
    **QUESTIONS_STRICT_V8_AUCC_COMPACT,
    "jenis_penyelenggara": {
        "type": "choice",
        "instructions": JENIS_V7_INSTRUCTIONS,
        "criteria": JENIS_V7_CRITERIA,
    },
}
VARIANTS = {
    "control": QUESTIONS,
    "strict_hierarchy": QUESTIONS_STRICT,
    "predicate_max": PREDICATE_QUESTIONS,
    "strict_v2": QUESTIONS_STRICT_V2,
    "strict_v3": QUESTIONS_STRICT_V3,
    "strict_v4": QUESTIONS_STRICT_V4,
    "strict_v5": QUESTIONS_STRICT_V5,
    "strict_v6": QUESTIONS_STRICT_V6,
    "strict_v7": QUESTIONS_STRICT_V7,
    "strict_v7b": QUESTIONS_STRICT_V7B,
    "strict_v8_aucc": QUESTIONS_STRICT_V8_AUCC,
    "strict_v8_aucc_compact": QUESTIONS_STRICT_V8_AUCC_COMPACT,
    "strict_v8_aucc_compact_v2": QUESTIONS_STRICT_V8_AUCC_COMPACT_V2,
}

ORGANIZER_ABLATION_RE = re.compile(
    r"universitas|unair|airlangga|bem\b|hima\b|himpunan|fakultas|program studi|departemen|"
    r"kementerian|kominfo|direktorat|rektorat|lembaga|yayasan|ukm|bso|politeknik|institut|"
    r"sekolah tinggi|ipb|ub\b|its\b|ugm|unpad|undip|unesa|unsoed|uns\b|stan|stis|telkom|uksw",
    re.IGNORECASE,
)
ENTITY_MUTATIONS = [
    (re.compile(r"Universitas\s+Airlangga", re.IGNORECASE), "Universitas Negeri Semarang"),
    (re.compile(r"\bUNAIR\b", re.IGNORECASE), "UNS"),
    (re.compile(r"Airlangga", re.IGNORECASE), "Semarang"),
    (re.compile(r"Universitas\s+Brawijaya", re.IGNORECASE), "Universitas Diponegoro"),
    (re.compile(r"Brawijaya\s+University", re.IGNORECASE), "Diponegoro University"),
    (re.compile(r"IPB\s+University", re.IGNORECASE), "Universitas Gadjah Mada"),
    (re.compile(r"\bIPB\b", re.IGNORECASE), "UGM"),
    (re.compile(r"Fakultas\s+Teknologi\s+Maju\s+dan\s+Multidisiplin", re.IGNORECASE), "Fakultas Sains dan Teknologi"),
    (re.compile(r"Fakultas\s+Ekonomi\s+dan\s+Bisnis", re.IGNORECASE), "Fakultas Ilmu Sosial dan Ilmu Politik"),
    (re.compile(r"Fakultas\s+Ilmu\s+Komputer", re.IGNORECASE), "Fakultas Teknik"),
    (re.compile(r"\bFTMM\b", re.IGNORECASE), "FST"),
    (re.compile(r"\bFEB\b", re.IGNORECASE), "FISIP"),
    (re.compile(r"Satya\s+Wacana\s+Christian\s+University", re.IGNORECASE), "Telkom University"),
    (re.compile(r"\bUKSW\b", re.IGNORECASE), "Telkom University"),
    (re.compile(r"Airnology", re.IGNORECASE), "InnoNova"),
    (re.compile(r"Dataquest", re.IGNORECASE), "DataSprint"),
    (re.compile(r"Gammafest", re.IGNORECASE), "DeltaFest"),
    (re.compile(r"Sport\s*Fes(?:t)?", re.IGNORECASE), "CampusSportFest"),
    (re.compile(r"Hology", re.IGNORECASE), "HoloCon"),
    (re.compile(r"GRADIANT", re.IGNORECASE), "ASCEND"),
    (re.compile(r"GELAR\s+RASA", re.IGNORECASE), "GELAR KARYA"),
    (re.compile(r"BINARY", re.IGNORECASE), "FOUNDATION"),
    (re.compile(r"SIDConnect", re.IGNORECASE), "TalentBridge"),
    (re.compile(r"FIT\s+COMPETITION", re.IGNORECASE), "NEXT COMPETITION"),
    (re.compile(r"BLUE\s+TECHNO\s+FESTIVAL", re.IGNORECASE), "GREEN TECHNO FESTIVAL"),
]
NOISE_CONFUSIONS = {"5": "S", "8": "B", "0": "O", "1": "I"}


def state_for_input(raw_text: str, state_mode: str) -> str:
    if state_mode == "raw":
        return raw_text
    from app.services.field_extractor import extract_certificate_fields

    fields = extract_certificate_fields(raw_text)
    rows: list[str] = []
    for label, key in (
        ("Peran", "raw_role"),
        ("Nama kegiatan", "nama_kegiatan_sertifikasi"),
        ("Penyelenggara", "penyelenggara_kegiatan"),
        ("Nomor", "nomor_bukti_fisik_nomor_sertifikasi"),
        ("Tanggal mulai", "waktu_mulai_pelaksanaan"),
        ("Tanggal selesai", "waktu_selesai_pelaksanaan"),
    ):
        value = getattr(fields.get(key), "value", fields.get(key))
        if value:
            rows.append(f"{label}: {value}")
    if not rows:
        return raw_text
    return raw_text.strip() + "\n\n[BUKTI EKSTRAKSI]\n" + "\n".join(rows)


def apply_ood_transform(raw_text: str, stem: str, ood_transform: str) -> str:
    if ood_transform == "none":
        return raw_text
    if ood_transform == "entity":
        text = raw_text
        for pattern, replacement in ENTITY_MUTATIONS:
            text = pattern.sub(replacement, text)
        return text
    if ood_transform == "organizer_ablation":
        return ORGANIZER_ABLATION_RE.sub("[PENYELENGGARA_DIHAPUS]", raw_text)
    if ood_transform.startswith("noise"):
        level = int(ood_transform.removeprefix("noise")) / 100.0
        rng = random.Random(f"{stem}:{level}")
        chars = list(raw_text)
        for i, ch in enumerate(chars):
            if ch.isalnum() and rng.random() < level and ch in NOISE_CONFUSIONS:
                chars[i] = NOISE_CONFUSIONS[ch]
        out = "".join(chars)
        parts = out.split(" ")
        merged = [parts[0]]
        for word in parts[1:]:
            if word and rng.random() < level * 0.1:
                merged[-1] += word
            else:
                merged.append(word)
        return " ".join(merged)
    raise ValueError(f"Transform OOD tidak dikenal: {ood_transform}")


def load_env() -> None:
    load_dotenv(REPO_ROOT / ".env", override=False)
    load_dotenv(REPO_ROOT / ".env.google", override=False)


def pc95(values: list[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[max(0, idx)]


def call_jev(
    raw_text: str,
    *,
    url: str,
    api_key: str,
    model: str,
    session_id: str,
    questions: dict[str, Any],
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    payload = {"model": model, "state": raw_text, "questions": questions}
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": USER_AGENT,
        "x-opencode-session": session_id,
    }
    data = json.dumps(payload).encode("utf-8")
    started = time.perf_counter()
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                body = json.loads(resp.read().decode("utf-8"))
            return {
                "ok": True,
                "latency_s": time.perf_counter() - started,
                "body": body,
                "error": None,
                "attempts": attempt + 1,
            }
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:300]
            last_err = f"HTTP {e.code}: {detail}"
            if e.code not in (429, 500, 502, 503, 504):
                break
        except Exception as e:  # noqa: BLE001
            last_err = f"{type(e).__name__}: {e}"
        if attempt < 2:
            time.sleep(1.5 * (attempt + 1))
    return {
        "ok": False,
        "latency_s": time.perf_counter() - started,
        "body": None,
        "error": last_err,
        "attempts": 3,
    }


def parse_answers(body: dict[str, Any] | None) -> tuple[dict[str, str | None], dict[str, Any]]:
    preds: dict[str, str | None] = {key: None for key in ANSWER_LABELS}
    meta: dict[str, Any] = {}
    if not isinstance(body, dict):
        return preds, meta
    answers = body.get("answers")
    if isinstance(answers, dict):
        for key, labels in ANSWER_LABELS.items():
            item = answers.get(key)
            if isinstance(item, dict):
                choice = item.get("choice")
                preds[key] = choice if choice in labels else None
                meta[key] = {
                    "confidence": item.get("confidence"),
                    "probabilities": item.get("probabilities"),
                    "raw_choice": choice,
                }
    usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
    oc = usage.get("opencode") if isinstance(usage.get("opencode"), dict) else {}
    meta["usage"] = {
        "input_tokens": int(usage.get("input_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or 0),
        "cost_usd": float(usage.get("cost") or 0.0),
        "list_cost_usd": float(oc.get("list_cost") or 0.0),
        "allowance_usd": float(oc.get("allowance") or 0.0),
        "billing_source": oc.get("billing_source"),
    }
    return preds, meta


def parse_predicate_answers(body: dict[str, Any] | None) -> tuple[dict[str, str | None], dict[str, Any]]:
    preds, meta = parse_answers(body)
    if not isinstance(body, dict):
        return preds, meta
    answers = body.get("answers")
    probs: dict[str, float] = {}
    if isinstance(answers, dict):
        for label, key in PREDICATE_LABEL_KEYS.items():
            item = answers.get(key)
            if isinstance(item, dict):
                val = item.get("noul", item.get("probability"))
                if isinstance(val, (int, float)):
                    probs[label] = float(val)
    if probs:
        best_label = max(probs, key=lambda k: probs[k])
        preds["tingkat"] = best_label
        meta["tingkat"] = {
            "confidence": probs[best_label],
            "probabilities": probs,
            "raw_choice": best_label,
        }
    return preds, meta


def macro_f1(y_true: list[str], y_pred: list[str | None], labels: tuple[str, ...]) -> float:
    f1s: list[float] = []
    for label in labels:
        tp = sum(1 for t, p in zip(y_true, y_pred) if t == label and p == label)
        fp = sum(1 for t, p in zip(y_true, y_pred) if t != label and p == label)
        fn = sum(1 for t, p in zip(y_true, y_pred) if t == label and p != label)
        denom = 2 * tp + fp + fn
        f1s.append((2 * tp / denom) if denom else 0.0)
    return sum(f1s) / len(f1s)


def per_class_counts(y_true: list[str], y_pred: list[str | None]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for label in sorted(set(y_true)):
        tp = sum(1 for t, p in zip(y_true, y_pred) if t == label and p == label)
        fp = sum(1 for t, p in zip(y_true, y_pred) if t != label and p == label)
        fn = sum(1 for t, p in zip(y_true, y_pred) if t == label and p != label)
        out[label] = {"tp": tp, "fp": fp, "fn": fn, "support": y_true.count(label)}
    return out


def review_summary(records: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for field in ("tingkat", "jenis_penyelenggara", "jenis_kegiatan", "prestasi_partisipasi_jabatan"):
        rows = [
            (float(r[f"conf_{field}"]), bool(r[f"ok_{field}"]))
            for r in records
            if r.get(f"conf_{field}") is not None
        ]
        if not rows:
            continue
        wrong = sum(1 for _, ok in rows if not ok)
        thresholds: dict[str, Any] = {}
        for threshold in (0.5, 0.6, 0.7, 0.8, 0.9):
            review = sum(1 for conf, _ in rows if conf < threshold)
            caught = sum(1 for conf, ok in rows if conf < threshold and not ok)
            thresholds[str(threshold)] = {
                "review_count": review,
                "review_pct": 100.0 * review / max(len(rows), 1),
                "error_capture_pct": 100.0 * caught / max(wrong, 1),
            }
        out[field] = {"wrong_count": wrong, "thresholds": thresholds}
    return out


def baseline_predictions(raw_text: str) -> dict[str, Any]:
    fields = extract_certificate_fields(raw_text)
    combined = apply_combined_v4_2(fields, raw_text)
    mapped = map_fields_to_form(combined, tahun_akademik="2024/2025", bukti_fisik="Sertifikat")
    org_field = mapped.get("penyelenggara_kegiatan")
    organizer = getattr(org_field, "value", None) or ""
    route_val, route_rule = route_tingkat_trace(raw_text, organizer)
    staging_fields = dict(combined)
    staging_fields.update(mapped)
    resolution = resolve_khp_master_fields(raw_text, staging_fields)
    def label(field: str) -> str | None:
        match = resolution.fields.get(field)
        return match.label if match is not None else None
    return {
        "offline_tingkat": getattr(mapped.get("tingkat"), "value", None),
        "offline_jenis_penyelenggara": getattr(mapped.get("jenis_penyelenggara"), "value", None),
        "offline_jenis_kegiatan": label("jenis_kegiatan"),
        "offline_prestasi_partisipasi_jabatan": label("prestasi_partisipasi_jabatan"),
        "offline_kelompok_kegiatan": label("kelompok_kegiatan"),
        "offline_id_kegiatan_2": resolution.id_kegiatan_2,
        "offline_lookup_status": resolution.lookup_status,
        "offline_master_status": resolution.status,
        "router_tingkat": route_val,
        "router_rule": route_rule,
    }


def lookup_jev_kegiatan_2(
    pred_tingkat: str | None,
    pred_jenis_kegiatan: str | None,
    pred_prestasi: str | None,
    catalog: Any,
) -> tuple[int | None, str]:
    if catalog is None:
        return None, "not_loaded"
    activity_id = AUCC_ACTIVITY_ID_BY_LABEL.get(pred_jenis_kegiatan or "")
    level_id = AUCC_LEVEL_ID_BY_LABEL.get(pred_tingkat or "")
    role_id = AUCC_ROLE_ID_BY_LABEL.get(pred_prestasi or "")
    if activity_id is None or level_id is None or role_id is None:
        return None, "missing_prediction"
    return lookup_kegiatan_2(
        catalog.kegiatan2_rows,
        id_kegiatan_1=activity_id,
        id_tingkat=level_id,
        id_jabatan_prestasi=role_id,
    )


def load_gemini_reference(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        m = json.loads(path.read_text(encoding="utf-8"))
        v2 = m.get("V2_CANDIDATE_8F", {})
        pf = v2.get("per_field", {})
        return {
            "source": str(path.relative_to(REPO_ROOT)),
            "model": "gemini-3.1-flash-lite",
            "tingkat_exact_pct": (pf.get("tingkat") or {}).get("exact_pct"),
            "jenis_penyelenggara_exact_pct": (pf.get("jenis_penyelenggara") or {}).get("exact_pct"),
            "mean_latency_s": (v2.get("latency") or {}).get("mean_s"),
            "cost_idr_per_doc": (v2.get("tokens") or {}).get("cost_idr_per_doc"),
            "avg_tokens": (v2.get("tokens") or {}).get("avg_tokens"),
        }
    except Exception:
        return {}


def write_artifacts(out_dir: Path, records: list[dict[str, Any]], metrics: dict[str, Any], gate: dict[str, Any], *, exp_id: str, variant: str, questions: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    # 1. CSV per-cert
    fieldnames = [
        "stem", "gt_tingkat", "pred_tingkat", "ok_tingkat", "conf_tingkat",
        "gt_jenis_penyelenggara", "pred_jenis_penyelenggara", "ok_jenis_penyelenggara", "conf_jenis_penyelenggara",
        "gt_jenis_kegiatan", "pred_jenis_kegiatan", "ok_jenis_kegiatan", "conf_jenis_kegiatan", "offline_jenis_kegiatan",
        "gt_prestasi_partisipasi_jabatan", "pred_prestasi_partisipasi_jabatan", "ok_prestasi_partisipasi_jabatan", "conf_prestasi_partisipasi_jabatan", "offline_prestasi_partisipasi_jabatan",
        "gt_kelompok_kegiatan", "pred_kelompok_kegiatan", "ok_kelompok_kegiatan", "offline_kelompok_kegiatan",
        "jev_id_kegiatan_2", "jev_lookup_status", "offline_id_kegiatan_2", "offline_lookup_status", "offline_master_status",
        "offline_tingkat", "offline_jenis_penyelenggara", "router_tingkat", "router_rule",
        "latency_s", "input_tokens", "output_tokens", "list_cost_usd", "allowance_usd", "error",
        "raw_len", "state_mode", "ood_transform", "state_sha256",
    ]
    with open(out_dir / "per_cert_results.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in records:
            w.writerow({k: r.get(k) for k in fieldnames})
    # 2. JSONL
    with open(out_dir / "per_cert_results.jsonl", "w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    # 3. JSON metrics/manifest
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2, ensure_ascii=False), encoding="utf-8")
    manifest = {
        "experiment_id": exp_id,
        "variant": variant,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "dataset": "Ground_Truth_Unified_AUCC.csv",
        "n": len(records),
        "raw_texts_dir": str(DEFAULT_RAW_DIR.relative_to(REPO_ROOT)),
        "model": os.getenv("OPENCODE_GO_MODEL", "jev-1.16"),
        "endpoint": os.getenv("OPENCODE_GO_BASE_URL", DEFAULT_URL),
        "state_mode": metrics.get("state_mode", "raw"),
        "ood_transform": metrics.get("ood_transform", "none"),
        "gate": gate,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    # 4. XLSX
    try:
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "Per Cert"
        ws.append(fieldnames)
        for r in records:
            ws.append([r.get(k) for k in fieldnames])
        ws2 = wb.create_sheet("Metrics")
        for k, v in metrics.items():
            if isinstance(v, (dict, list)):
                ws2.append([k, json.dumps(v, ensure_ascii=False)])
            else:
                ws2.append([k, v])
        wb.save(out_dir / "results.xlsx")
    except Exception as e:  # noqa: BLE001
        metrics["xlsx_error"] = str(e)
    # 5. Markdown summary + prompt registry
    gem = metrics.get("gemini_reference", {})
    lines = [
        f"# {exp_id} — Jev 1.16 Classifier untuk tingkat & jenis_penyelenggara",
        "",
        f"- Varian rubrik: `{variant}`",
        "",
        f"- Waktu: {manifest['created_at']}",
        f"- Dataset: `Ground_Truth_Unified_AUCC.csv` (N={len(records)})",
        f"- Raw OCR: `{manifest['raw_texts_dir']}` (produksi-equivalent, 104 dokumen)",
        f"- Model: `{manifest['model']}` via System One (`{manifest['endpoint']}`)",
        "- Catatan: Jev adalah decision model; benchmark ini hanya field enum, bukan pengganti ekstraksi teks bebas Gemini.",
        "",
        "## Hasil",
        f"- Jev tingkat exact: **{metrics['jev']['tingkat']['exact_pct']:.2f}%** ({metrics['jev']['tingkat']['exact_count']}/{len(records)}) | macro-F1 {metrics['jev']['tingkat']['macro_f1']:.4f}",
        f"- Jev jenis_penyelenggara exact: **{metrics['jev']['jenis_penyelenggara']['exact_pct']:.2f}%** ({metrics['jev']['jenis_penyelenggara']['exact_count']}/{len(records)}) | macro-F1 {metrics['jev']['jenis_penyelenggara']['macro_f1']:.4f}",
        f"- Latensi mean/p95: {metrics['jev']['latency']['mean_s']:.3f}s / {metrics['jev']['latency']['p95_s']:.3f}s | error rate {metrics['jev']['error_rate_pct']:.2f}%",
        f"- Token rata-rata: {metrics['jev']['tokens']['avg_input']:.1f} input / {metrics['jev']['tokens']['avg_output']:.1f} output; list cost total ${metrics['jev']['tokens']['total_list_cost_usd']:.6f} (~Rp{metrics['jev']['tokens']['total_list_cost_idr']:.2f})",
        *(
            [
                f"- Jev jenis_kegiatan exact: **{metrics['jev']['jenis_kegiatan']['exact_pct']:.2f}%** ({metrics['jev']['jenis_kegiatan']['exact_count']}/{len(records)}) | macro-F1 {metrics['jev']['jenis_kegiatan']['macro_f1']:.4f}",
                f"- Jev prestasi exact: **{metrics['jev']['prestasi_partisipasi_jabatan']['exact_pct']:.2f}%** ({metrics['jev']['prestasi_partisipasi_jabatan']['exact_count']}/{len(records)}) | macro-F1 {metrics['jev']['prestasi_partisipasi_jabatan']['macro_f1']:.4f}",
                f"- Jev kelompok_kegiatan turunan exact: **{metrics['jev']['kelompok_kegiatan']['exact_pct']:.2f}%** ({metrics['jev']['kelompok_kegiatan']['exact_count']}/{len(records)})",
                f"- Jev kegiatan_2 matched: {metrics['jev']['kegiatan_2']['matched_count']}/{len(records)} ({metrics['jev']['kegiatan_2']['matched_pct']:.2f}%) vs baseline {metrics['jev']['kegiatan_2']['baseline_matched_count']}/{len(records)}",
            ]
            if "jenis_kegiatan" in questions
            else []
        ),
        "",
        "## Baseline deterministik (104 dokumen yang sama)",
        f"- Offline Combined v4.2 tingkat: {metrics['baseline_offline']['tingkat']['exact_pct']:.2f}% | jenis: {metrics['baseline_offline']['jenis_penyelenggara']['exact_pct']:.2f}%",
        *(
            [
                f"- Resolver deterministik jenis_kegiatan: {metrics['baseline_offline']['jenis_kegiatan']['exact_pct']:.2f}% | prestasi: {metrics['baseline_offline']['prestasi_partisipasi_jabatan']['exact_pct']:.2f}% | kelompok: {metrics['baseline_offline']['kelompok_kegiatan']['exact_pct']:.2f}%",
            ]
            if "jenis_kegiatan" in questions
            else []
        ),
        f"- Router tingkat: {metrics['baseline_router']['tingkat']['exact_pct']:.2f}% (None dihitung salah), unrouted={metrics['baseline_router']['unrouted_count']}",
        "",
        "## Referensi Gemini 3.1 Flash-Lite (8-field prompt, EXP-ALL6F-PROMPT-007)",
        f"- tingkat: {gem.get('tingkat_exact_pct')}% | jenis_penyelenggara: {gem.get('jenis_penyelenggara_exact_pct')}%",
        f"- Latensi mean: {gem.get('mean_latency_s')}s | Biaya: Rp{gem.get('cost_idr_per_doc')}/dok",
        "",
        "## Gate",
        f"- `decision_valid >= 99%`: {'PASS' if gate['decision_valid_ok'] else 'FAIL'} ({gate['decision_valid_pct']:.2f}%)",
        f"- `tingkat >= Gemini - 1pt`: {'PASS' if gate['tingkat_ok'] else 'FAIL'}",
        f"- `jenis_penyelenggara >= Gemini - 1pt`: {'PASS' if gate['jenis_penyelenggara_ok'] else 'FAIL'}",
        f"- `biaya < Gemini`: {'PASS' if gate['cost_ok'] else 'FAIL'} (Jev Rp{gate['cost_per_doc_idr']:.4f}/dok vs Gemini Rp{gate['gemini_cost_idr_per_doc']})",
        *(
            [
                f"- `jenis_kegiatan >= baseline`: {'PASS' if gate.get('jenis_kegiatan_ok') else 'FAIL'}",
                f"- `prestasi >= baseline`: {'PASS' if gate.get('prestasi_ok') else 'FAIL'}",
                f"- `kegiatan_2 matched >= baseline`: {'PASS' if gate.get('kegiatan_2_ok') else 'FAIL'}",
                f"- `biaya <= Rp2/dok`: {'PASS' if gate.get('cost_cap_ok') else 'FAIL'}",
                f"- `p95 <= 1,3 detik`: {'PASS' if gate.get('p95_ok') else 'FAIL'}",
            ]
            if "jenis_kegiatan" in questions
            else []
        ),
        f"- Verdict keseluruhan: **{gate['verdict']}**",
        "",
        "## Keterbatasan",
        "- Ini bukan bukti pengganti Gemini: Jev tidak bisa menghasilkan field teks bebas (nama kegiatan, nomor, penyelenggara, tanggal).",
        "- State Jev adalah raw OCR; tidak ada tool/grounding. Confidence adalah output model, belum terkalibrasi.",
        f"- Concurrency yang diuji: {metrics.get('concurrency', 1)} paralel; latensi di atas adalah latensi per request.",
    ]
    (out_dir / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    registry = [
        f"# Prompt Registry — {exp_id}",
        "",
        f"Varian: `{variant}`. Model: `jev-1.16` (OpenCode Go System One). Bukan chat completion.",
        "",
        "## Questions (verbatim)",
        "```json",
        json.dumps(questions, indent=2, ensure_ascii=False),
        "```",
        "",
        "## Cara pemakaian",
        f"`state` = raw OCR dari corpus `docs/experiments/EXP-ALL6F-PROMPT-001/raw_texts` dengan state_mode=`{metrics.get('state_mode', 'raw')}` dan ood_transform=`{metrics.get('ood_transform', 'none')}`.",
        "Endpoint: `POST https://opencode.ai/inference/go/systemone/v1/systemone`; header `Authorization: Bearer <OPENCODE_GO_API_KEY>`, `x-opencode-session`, `User-Agent`.",
    ]
    (out_dir / "prompt_registry.md").write_text("\n".join(registry) + "\n", encoding="utf-8")
    # 5-format required: include variant_comparisons.csv too
    with open(out_dir / "variant_comparisons.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["variant", "tingkat_exact_pct", "jenis_penyelenggara_exact_pct", "macro_f1_avg", "mean_latency_s", "cost_idr_per_doc", "note"])
        w.writerow(["jev-1.16", f"{metrics['jev']['tingkat']['exact_pct']:.2f}", f"{metrics['jev']['jenis_penyelenggara']['exact_pct']:.2f}", f"{(metrics['jev']['tingkat']['macro_f1'] + metrics['jev']['jenis_penyelenggara']['macro_f1'])/2:.4f}", f"{metrics['jev']['latency']['mean_s']:.3f}", f"{metrics['jev']['tokens']['total_list_cost_idr'] / max(len(records), 1):.4f}", f"decision model; {len(questions)} choice questions"])
        w.writerow(["offline_combined_v4_2", f"{metrics['baseline_offline']['tingkat']['exact_pct']:.2f}", f"{metrics['baseline_offline']['jenis_penyelenggara']['exact_pct']:.2f}", "", "", "0", "deterministic baseline"])
        if gem:
            w.writerow(["gemini-3.1-flash-lite", f"{gem.get('tingkat_exact_pct')}", f"{gem.get('jenis_penyelenggara_exact_pct')}", "", f"{gem.get('mean_latency_s')}", f"{gem.get('cost_idr_per_doc')}", "reference EXP-ALL6F-PROMPT-007; full 8-field extraction"])


def run_benchmark(out_dir: Path, gt_path: Path, raw_dir: Path, limit: int | None = None, *, exp_id: str = EXP_ID, variant: str = "control", concurrency: int = 1, state_mode: str = "raw", ood_transform: str = "none") -> dict[str, Any]:
    if variant not in VARIANTS:
        raise ValueError(f"Varian tidak dikenal: {variant}")
    questions = VARIANTS[variant]
    is_aucc_variant = "jenis_kegiatan" in questions
    load_env()
    api_key = os.getenv("OPENCODE_GO_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENCODE_GO_API_KEY kosong; isi di .env lokal")
    url = os.getenv("OPENCODE_GO_BASE_URL", DEFAULT_URL).strip() or DEFAULT_URL
    model = os.getenv("OPENCODE_GO_MODEL", "jev-1.16").strip() or "jev-1.16"
    session_id = str(uuid.uuid4())
    aucc_catalog = get_default_aucc_catalog()
    with open(gt_path, encoding="utf-8") as f:
        gt_rows = list(csv.DictReader(f))
    if limit and limit > 0:
        gt_rows = gt_rows[:limit]
    if out_dir.exists() and any(out_dir.iterdir()):
        raise RuntimeError(f"Folder eksperimen sudah ada dan tidak boleh ditimpa (immutability): {out_dir}")
    out_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    latencies: list[float] = []
    input_tokens: list[int] = []
    output_tokens: list[int] = []
    list_costs: list[float] = []
    allowance_costs: list[float] = []
    errors = 0
    valid_decisions = 0
    pending: list[tuple[dict[str, str], str, str | None, str | None, dict[str, Any] | None, str | None]] = []
    for row in gt_rows:
        fname = row["Nama File"].strip()
        stem = Path(fname).stem
        raw_path = raw_dir / f"{stem}.txt"
        if not raw_path.exists():
            pending.append((row, stem, None, None, None, f"missing_raw_text:{raw_path}"))
            continue
        raw_text = raw_path.read_text(encoding="utf-8", errors="replace")
        transformed = apply_ood_transform(raw_text, stem, ood_transform)
        state_text = state_for_input(transformed, state_mode)
        pending.append((row, stem, raw_text, state_text, baseline_predictions(raw_text), None))
    to_call = [p for p in pending if p[2] is not None]

    def _call(item: tuple[dict[str, str], str, str | None, str | None, dict[str, Any] | None, str | None]) -> dict[str, Any]:
        return call_jev(item[3] or "", url=url, api_key=api_key, model=model, session_id=session_id, questions=questions)

    if concurrency > 1:
        with ThreadPoolExecutor(max_workers=concurrency) as ex:
            responses = list(ex.map(_call, to_call))
    else:
        responses = [_call(p) for p in to_call]
    resp_iter = iter(responses)
    for idx, (row, stem, raw_text, state_text, base, missing_err) in enumerate(pending, 1):
        if raw_text is None:
            records.append({"stem": stem, "error": missing_err, "gt_tingkat": row.get("Tingkat", "").strip(), "gt_jenis_penyelenggara": row.get("Jenis Penyelenggara", "").strip()})
            errors += 1
            continue
        resp = next(resp_iter)
        if variant == "predicate_max":
            preds, meta = parse_predicate_answers(resp["body"])
        else:
            preds, meta = parse_answers(resp["body"])
        if not resp["ok"]:
            errors += 1
        usage = meta.get("usage", {})
        lat = float(resp["latency_s"])
        latencies.append(lat)
        input_tokens.append(int(usage.get("input_tokens", 0)))
        output_tokens.append(int(usage.get("output_tokens", 0)))
        list_costs.append(float(usage.get("list_cost_usd", 0.0)))
        allowance_costs.append(float(usage.get("allowance_usd", 0.0)))
        required_keys = ["tingkat", "jenis_penyelenggara"]
        if is_aucc_variant:
            required_keys.extend(["jenis_kegiatan", "prestasi_partisipasi_jabatan"])
        if all(preds.get(key) is not None for key in required_keys):
            valid_decisions += 1
        gt_t = row.get("Tingkat", "").strip()
        gt_j = row.get("Jenis Penyelenggara", "").strip()
        gt_jk = row.get("Jenis Kegiatan", "").strip()
        gt_ppj = row.get("Prestasi / Partisipasi / Jabatan", "").strip()
        gt_kel = row.get("Kelompok Kegiatan", "").strip()
        pred_jk = preds.get("jenis_kegiatan")
        pred_ppj = preds.get("prestasi_partisipasi_jabatan")
        pred_kel = AUCC_GROUP_BY_ACTIVITY.get(pred_jk) if pred_jk else None
        jev_k2, jev_lookup_status = (
            lookup_jev_kegiatan_2(preds["tingkat"], pred_jk, pred_ppj, aucc_catalog)
            if is_aucc_variant
            else (None, "not_applicable")
        )
        records.append({
            "stem": stem,
            "gt_tingkat": gt_t,
            "pred_tingkat": preds["tingkat"],
            "ok_tingkat": preds["tingkat"] == gt_t,
            "conf_tingkat": (meta.get("tingkat") or {}).get("confidence"),
            "gt_jenis_penyelenggara": gt_j,
            "pred_jenis_penyelenggara": preds["jenis_penyelenggara"],
            "ok_jenis_penyelenggara": preds["jenis_penyelenggara"] == gt_j,
            "conf_jenis_penyelenggara": (meta.get("jenis_penyelenggara") or {}).get("confidence"),
            "gt_jenis_kegiatan": gt_jk,
            "pred_jenis_kegiatan": pred_jk,
            "ok_jenis_kegiatan": pred_jk == gt_jk,
            "conf_jenis_kegiatan": (meta.get("jenis_kegiatan") or {}).get("confidence"),
            "offline_jenis_kegiatan": base["offline_jenis_kegiatan"],
            "gt_prestasi_partisipasi_jabatan": gt_ppj,
            "pred_prestasi_partisipasi_jabatan": pred_ppj,
            "ok_prestasi_partisipasi_jabatan": pred_ppj == gt_ppj,
            "conf_prestasi_partisipasi_jabatan": (meta.get("prestasi_partisipasi_jabatan") or {}).get("confidence"),
            "offline_prestasi_partisipasi_jabatan": base["offline_prestasi_partisipasi_jabatan"],
            "gt_kelompok_kegiatan": gt_kel,
            "pred_kelompok_kegiatan": pred_kel,
            "ok_kelompok_kegiatan": pred_kel == gt_kel,
            "offline_kelompok_kegiatan": base["offline_kelompok_kegiatan"],
            "jev_id_kegiatan_2": jev_k2,
            "jev_lookup_status": jev_lookup_status,
            "offline_id_kegiatan_2": base["offline_id_kegiatan_2"],
            "offline_lookup_status": base["offline_lookup_status"],
            "offline_master_status": base["offline_master_status"],
            "offline_tingkat": base["offline_tingkat"],
            "offline_jenis_penyelenggara": base["offline_jenis_penyelenggara"],
            "router_tingkat": base["router_tingkat"],
            "router_rule": base["router_rule"],
            "latency_s": lat,
            "input_tokens": int(usage.get("input_tokens", 0)),
            "output_tokens": int(usage.get("output_tokens", 0)),
            "list_cost_usd": float(usage.get("list_cost_usd", 0.0)),
            "allowance_usd": float(usage.get("allowance_usd", 0.0)),
            "billing_source": usage.get("billing_source"),
            "error": resp["error"],
            "attempts": resp["attempts"],
            "tingkat_meta": meta.get("tingkat"),
            "jenis_penyelenggara_meta": meta.get("jenis_penyelenggara"),
            "jenis_kegiatan_meta": meta.get("jenis_kegiatan"),
            "prestasi_partisipasi_jabatan_meta": meta.get("prestasi_partisipasi_jabatan"),
            "raw_text_sha256": __import__("hashlib").sha256(raw_text.encode("utf-8")).hexdigest()[:16],
            "raw_len": len(raw_text),
            "state_mode": state_mode,
            "ood_transform": ood_transform,
            "state_sha256": __import__("hashlib").sha256((state_text or raw_text).encode("utf-8")).hexdigest()[:16],
        })
        if idx % 10 == 0 or idx == len(gt_rows):
            print(f"[{idx}/{len(gt_rows)}] last={stem} ok_t={records[-1]['ok_tingkat']} ok_j={records[-1]['ok_jenis_penyelenggara']} lat={lat:.2f}s", flush=True)
    n = len(records)
    gt_t_list = [r.get("gt_tingkat", "") for r in records]
    ap_t = [r.get("pred_tingkat") for r in records]
    gt_j_list = [r.get("gt_jenis_penyelenggara", "") for r in records]
    ap_j = [r.get("pred_jenis_penyelenggara") for r in records]
    exact_t = sum(1 for t, p in zip(gt_t_list, ap_t) if t == p)
    exact_j = sum(1 for t, p in zip(gt_j_list, ap_j) if t == p)
    gt_jk_list = [r.get("gt_jenis_kegiatan", "") for r in records]
    ap_jk = [r.get("pred_jenis_kegiatan") for r in records]
    gt_ppj_list = [r.get("gt_prestasi_partisipasi_jabatan", "") for r in records]
    ap_ppj = [r.get("pred_prestasi_partisipasi_jabatan") for r in records]
    gt_kel_list = [r.get("gt_kelompok_kegiatan", "") for r in records]
    ap_kel = [r.get("pred_kelompok_kegiatan") for r in records]
    exact_jk = sum(1 for t, p in zip(gt_jk_list, ap_jk) if t == p)
    exact_ppj = sum(1 for t, p in zip(gt_ppj_list, ap_ppj) if t == p)
    exact_kel = sum(1 for t, p in zip(gt_kel_list, ap_kel) if t == p)
    off_t = sum(1 for t, p in zip(gt_t_list, [r.get("offline_tingkat") for r in records]) if t == p)
    off_j = sum(1 for t, p in zip(gt_j_list, [r.get("offline_jenis_penyelenggara") for r in records]) if t == p)
    off_jk = sum(1 for t, p in zip(gt_jk_list, [r.get("offline_jenis_kegiatan") for r in records]) if t == p)
    off_ppj = sum(1 for t, p in zip(gt_ppj_list, [r.get("offline_prestasi_partisipasi_jabatan") for r in records]) if t == p)
    off_kel = sum(1 for t, p in zip(gt_kel_list, [r.get("offline_kelompok_kegiatan") for r in records]) if t == p)
    jev_k2_matched = sum(1 for r in records if r.get("jev_lookup_status") == "matched")
    off_k2_matched = sum(1 for r in records if r.get("offline_lookup_status") == "matched")
    same_k2 = sum(
        1
        for r in records
        if r.get("jev_id_kegiatan_2") is not None
        and r.get("jev_id_kegiatan_2") == r.get("offline_id_kegiatan_2")
    )
    router_t = sum(1 for t, p in zip(gt_t_list, [r.get("router_tingkat") for r in records]) if t == p)
    unrouted = sum(1 for r in records if r.get("router_tingkat") is None)
    gem = load_gemini_reference(DEFAULT_BASELINE_METRICS)
    gt_t_ref = gem.get("tingkat_exact_pct")
    gt_j_ref = gem.get("jenis_penyelenggara_exact_pct")
    cost_per_doc_idr = (sum(list_costs) * 17758.0) / max(n, 1)
    gem_cost_idr = float(gem.get("cost_idr_per_doc") or 0.0)
    latency_p95 = pc95(latencies)
    gate = {
        "gate_definition": "decision_valid >= 99%; tingkat & jenis exact >= Gemini reference - 1.0pt (bila reference tersedia); biaya Jev < Gemini",
        "decision_valid_pct": 100.0 * valid_decisions / max(n, 1),
        "decision_valid_ok": (valid_decisions / max(n, 1)) >= 0.99,
        "tingkat_ok": (100.0 * exact_t / max(n, 1)) >= ((gt_t_ref or 0.0) - 1.0) if gt_t_ref is not None else False,
        "jenis_penyelenggara_ok": (100.0 * exact_j / max(n, 1)) >= ((gt_j_ref or 0.0) - 1.0) if gt_j_ref is not None else False,
        "cost_per_doc_idr": cost_per_doc_idr,
        "gemini_cost_idr_per_doc": gem_cost_idr,
        "cost_ok": bool(gem_cost_idr and cost_per_doc_idr < gem_cost_idr),
    }
    if is_aucc_variant:
        gate.update({
            "jenis_kegiatan_ok": exact_jk >= off_jk,
            "prestasi_ok": exact_ppj >= off_ppj,
            "kegiatan_2_ok": jev_k2_matched >= off_k2_matched,
            "cost_cap_ok": cost_per_doc_idr <= 2.0,
            "p95_ok": latency_p95 <= 1.3,
        })
        gate["verdict"] = "PASS" if all([
            gate["decision_valid_ok"],
            gate["tingkat_ok"],
            gate["jenis_penyelenggara_ok"],
            gate["cost_ok"],
            gate["jenis_kegiatan_ok"],
            gate["prestasi_ok"],
            gate["kegiatan_2_ok"],
            gate["cost_cap_ok"],
            gate["p95_ok"],
        ]) else "FAIL"
    else:
        gate["verdict"] = "PASS" if all([gate["decision_valid_ok"], gate["tingkat_ok"], gate["jenis_penyelenggara_ok"], gate["cost_ok"]]) else "FAIL"
    metrics = {
        "experiment_id": exp_id,
        "variant": variant,
        "state_mode": state_mode,
        "ood_transform": ood_transform,
        "concurrency": concurrency,
        "n": n,
        "jev": {
            "tingkat": {"exact_count": exact_t, "exact_pct": 100.0 * exact_t / max(n, 1), "macro_f1": macro_f1(gt_t_list, ap_t, TINGKAT_LABELS), "per_class": per_class_counts(gt_t_list, ap_t)},
            "jenis_penyelenggara": {"exact_count": exact_j, "exact_pct": 100.0 * exact_j / max(n, 1), "macro_f1": macro_f1(gt_j_list, ap_j, JENIS_LABELS), "per_class": per_class_counts(gt_j_list, ap_j)},
            "jenis_kegiatan": {"exact_count": exact_jk, "exact_pct": 100.0 * exact_jk / max(n, 1), "macro_f1": macro_f1(gt_jk_list, ap_jk, AUCC_ACTIVITY_LABELS), "per_class": per_class_counts(gt_jk_list, ap_jk)},
            "prestasi_partisipasi_jabatan": {"exact_count": exact_ppj, "exact_pct": 100.0 * exact_ppj / max(n, 1), "macro_f1": macro_f1(gt_ppj_list, ap_ppj, AUCC_ROLE_LABELS), "per_class": per_class_counts(gt_ppj_list, ap_ppj)},
            "kelompok_kegiatan": {"exact_count": exact_kel, "exact_pct": 100.0 * exact_kel / max(n, 1)},
            "kegiatan_2": {
                "matched_count": jev_k2_matched,
                "matched_pct": 100.0 * jev_k2_matched / max(n, 1),
                "baseline_matched_count": off_k2_matched,
                "baseline_matched_pct": 100.0 * off_k2_matched / max(n, 1),
                "same_id_count": same_k2,
                "same_id_pct": 100.0 * same_k2 / max(n, 1),
            },
            "latency": {
                "mean_s": statistics.fmean(latencies) if latencies else 0.0,
                "median_s": statistics.median(latencies) if latencies else 0.0,
                "p95_s": pc95(latencies),
                "total_s": sum(latencies),
            },
            "tokens": {
                "avg_input": statistics.fmean(input_tokens) if input_tokens else 0.0,
                "avg_output": statistics.fmean(output_tokens) if output_tokens else 0.0,
                "total_input": sum(input_tokens),
                "total_output": sum(output_tokens),
                "total_list_cost_usd": sum(list_costs),
                "total_allowance_usd": sum(allowance_costs),
                "total_list_cost_idr": sum(list_costs) * 17758.0,
            },
            "error_count": errors,
            "error_rate_pct": 100.0 * errors / max(n, 1),
            "confidence": {
                "mean_tingkat": statistics.fmean([r.get("conf_tingkat") or 0.0 for r in records if r.get("conf_tingkat") is not None]) if records else 0.0,
                "mean_jenis_penyelenggara": statistics.fmean([r.get("conf_jenis_penyelenggara") or 0.0 for r in records if r.get("conf_jenis_penyelenggara") is not None]) if records else 0.0,
                "mean_jenis_kegiatan": statistics.fmean([r.get("conf_jenis_kegiatan") or 0.0 for r in records if r.get("conf_jenis_kegiatan") is not None]) if records else 0.0,
                "mean_prestasi_partisipasi_jabatan": statistics.fmean([r.get("conf_prestasi_partisipasi_jabatan") or 0.0 for r in records if r.get("conf_prestasi_partisipasi_jabatan") is not None]) if records else 0.0,
            },
        },
        "baseline_offline": {
            "tingkat": {"exact_count": off_t, "exact_pct": 100.0 * off_t / max(n, 1)},
            "jenis_penyelenggara": {"exact_count": off_j, "exact_pct": 100.0 * off_j / max(n, 1)},
            "jenis_kegiatan": {"exact_count": off_jk, "exact_pct": 100.0 * off_jk / max(n, 1)},
            "prestasi_partisipasi_jabatan": {"exact_count": off_ppj, "exact_pct": 100.0 * off_ppj / max(n, 1)},
            "kelompok_kegiatan": {"exact_count": off_kel, "exact_pct": 100.0 * off_kel / max(n, 1)},
            "kegiatan_2": {"matched_count": off_k2_matched, "matched_pct": 100.0 * off_k2_matched / max(n, 1)},
        },
        "baseline_router": {
            "tingkat": {"exact_count": router_t, "exact_pct": 100.0 * router_t / max(n, 1)},
            "unrouted_count": unrouted,
        },
        "gemini_reference": gem,
        "review": review_summary(records),
        "gate": gate,
    }
    write_artifacts(out_dir, records, metrics, gate, exp_id=exp_id, variant=variant, questions=questions)
    return metrics


def main() -> None:
    parser = argparse.ArgumentParser(description="Benchmark classifier Jev 1.16 (tingkat, jenis penyelenggara, AUCC)")
    parser.add_argument("--gt-csv", type=Path, default=DEFAULT_GT)
    parser.add_argument("--raw-texts-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--exp-id", type=str, default=EXP_ID)
    parser.add_argument("--variant", type=str, default="control", choices=sorted(VARIANTS))
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--state-mode", type=str, default="raw", choices=["raw", "evidence"])
    parser.add_argument("--ood-transform", type=str, default="none", choices=["none", "entity", "noise10", "noise25", "noise50", "organizer_ablation"])
    args = parser.parse_args()
    metrics = run_benchmark(args.out_dir, args.gt_csv, args.raw_texts_dir, limit=args.limit, exp_id=args.exp_id, variant=args.variant, concurrency=args.concurrency, state_mode=args.state_mode, ood_transform=args.ood_transform)
    print(json.dumps({"metrics": metrics["jev"], "gate": metrics["gate"]}, indent=2))


if __name__ == "__main__":
    main()
