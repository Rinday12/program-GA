# Penanda Artifact Biner (results/*.enc)

Berkas di `Optimasi-Kunci-AES-GA/src/results/*.enc` adalah **ciphertext biner**
(AES-CBC, format `IV + ciphertext`, hasil `encrypt_file_aes` di
`src/app_main.py:433/521`), BUKAN teks dan BUKAN sumber kode.

Byte acak ciphertext secara alamiah bisa terdecode sebagai karakter "rusak"
(mojibake, CJK acak, dst.) bila dipindai dengan pemindai teks/encoding — ini
**bukan** indikasi bug encoding di sumber.

- Folder ini sudah diabaikan git lewat `.gitignore:8` (`results/`).
- **JANGAN** mencoba "memperbaiki"/rewrite isi ciphertext — mengubah byte-nya
  merusak kemiringan (integrity) data terenkripsi.
- Untuk keperluan pemeriksaan/maintenance, exclude `results/*.enc` (dan
  `uploads/`) dari cakupan pemindai catatan/encoding, atau abaikan temuan
  mojibake yang berasal dari berkas bertipe ini.

Keputusan menghapus berkas artifact uji (`results/test_flow_enc.png`,
`results/Jadwal_Pengawas_UTS_Gasal_2026-2027_Teknik_Elektro.docx.pdf.enc`)
milik pemilik — tidak dihapus otomatis oleh sesi review.
