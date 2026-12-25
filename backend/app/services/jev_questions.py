"""Shared Jev 1.16 decision-question contract.

Keep the production prompt and the benchmark variant byte-for-byte aligned.
"""

from __future__ import annotations

from typing import Any

from app.master_data import (
    FORM_OPTIONS,
    KHP_ACTIVITY_MASTER,
    KHP_ROLE_MASTER,
)

JEV_TINGKAT_LABELS = (
    "Internasional",
    "Nasional",
    "Universitas",
    "Fakultas",
    "Departemen/Program Studi",
    "Lainnya",
)
JEV_JENIS_PENYELENGGARA_LABELS = tuple(FORM_OPTIONS["jenis_penyelenggara"])
JEV_ACTIVITY_LABELS = tuple(label for _, label, _ in KHP_ACTIVITY_MASTER)
JEV_ROLE_LABELS = tuple(label for _, label in KHP_ROLE_MASTER)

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

JEV_QUESTIONS_COMPACT_V2: dict[str, Any] = {
    "tingkat": {
        "type": "choice",
        "instructions": STRICT_V6_INSTRUCTIONS,
        "criteria": STRICT_V6_CRITERIA,
    },
    "jenis_penyelenggara": {
        "type": "choice",
        "instructions": JENIS_V7_INSTRUCTIONS,
        "criteria": JENIS_V7_CRITERIA,
    },
    "jenis_kegiatan": {
        "type": "choice",
        "instructions": AUCC_ACTIVITY_INSTRUCTIONS,
        "criteria": {label: "" for label in JEV_ACTIVITY_LABELS},
    },
    "prestasi_partisipasi_jabatan": {
        "type": "choice",
        "instructions": AUCC_ROLE_INSTRUCTIONS,
        "criteria": {label: "" for label in JEV_ROLE_LABELS},
    },
}
