# CronHub — addım-addım quraşdırma və istifadə bələdçisi

Bu sənəd sıfırdan işlək sistemə qədər hər addımı əhatə edir: hansı repolar
lazımdır, serverdə nə quraşdırılır, job necə əlavə olunur, nə vaxt nə baş verir.

---

## 0. Ümumi mənzərə

**İki repo lazımdır.**

| repo | nədir | nə qədər dəyişir |
|---|---|---|
| `cronhub-exporter-config` | mühərrik (Python paketi), quraşdırma skriptləri, CI şablonu, offline paketlər | nadir |
| `cronhub-exporter-files` | joblar — qovluqlar və JSON faylları | hər gün |

**Bir server** (sizinki: Ubuntu 24.04). Serverdə UI yoxdur, baza yoxdur.
Joblar `/etc/cron.d/cronhub` faylından işə düşür, nəticələr Prometheus-a verilir.

Axın:

```
siz jobs/billing/x.json yazırsınız  (cronhub-exporter-files)
        │
        ▼  branch-ə push
   CI: cronhub-validate ──── yüklənməyən fayl heç vaxt keçmir
        │
        ▼
   CI: cronhub-fixup ──▶ short_id + $schema yazır ──▶ git-ə geri push
        │
        ▼  ssh: sudo cronhub-sync <branch> <sha>
   ┌──────────────────────────────────────────────┐
   │ SERVER — özü git-dən çəkir                   │
   │   fetch → staging-də yoxla → tətbiq et       │
   │   /etc/cron.d/cronhub yenidən yazılır        │
   │        │ hər N dəqiqə                        │
   │        ▼                                     │
   │   cronhub-run x.json → x.prom                │
   │        │                                     │
   │        ▼                                     │
   │   :9105/metrics ─────────────────────────────┼──▶ Prometheus ──▶ Grafana
   └──────────────────────────────────────────────┘
```

**Branch = sistem.** `AvisSystem` branch-i öz serverlərinə gedir və həmin
serverin bütün metrikləri `branch="AvisSystem"` daşıyır. `Haproxy` branch-i
ayrı. Beləcə Grafana-da sistemə görə filtr edirsiniz.

---

## 1. Birinci repo: `cronhub-exporter-config`

Bu, hazırda əlinizdə olan repodur. GitLab-da yaradın və `main`-ə push edin.

```bash
# GitLab-da boş layihə yaradın: ops/cronhub-exporter-config
cd cronhub-exporter
git remote add origin git@gitlab.example.com:ops/cronhub-exporter-config.git
git push -u origin main
```

Nə var içində:

```
cronhub/          mühərrik (Python, sıfır asılılıq)
deploy/           serverdə işlədəcəyiniz skriptlər
ci/jobs-repo.yml  ikinci reponun istifadə edəcəyi CI şablonu
vendor/           offline paketlər (Ubuntu .deb, wheel, Oracle zip)
tests/            140 unit test + integration.sh
grafana/          dashboard
```

> **Vacib:** `vendor/` qovluğu ~110 MB-dır. Repoya commit etmək istəmirsinizsə
> etməyin — quraşdırma skriptləri onun git-də olmasını yox, quraşdırma anında
> yanlarında olmasını tələb edir. Sadəcə serverə ayrıca köçürərsiniz.

---

## 2. İkinci repo: `cronhub-exporter-files`

Şablon hazırdır — kopyalayıb yeni repo edin:

```bash
cp -r cronhub-exporter-config/examples/cronhub-exporter-files ~/cronhub-exporter-files
cd ~/cronhub-exporter-files

git init -b AvisSystem          # ilk sisteminizin adı ilə
git add -A
git commit -m "initial jobs"
git remote add origin git@gitlab.example.com:ops/cronhub-exporter-files.git
git push -u origin AvisSystem
```

Strukturu:

```
jobs/
  _template.json               "_" ilə başlayır → job kimi işləmir, nümunədir
  billing/
    active-subscriptions.json  → folder="billing", job_id="billing.active-subscriptions"
  infra/
    queue-depth.json           → folder="infra"
schema/job.schema.json         redaktor yazarkən yoxlayır
short-ids.json                 job_id → nömrə (pipeline yazır, əl vurmayın)
.gitlab-ci.yml                 sadəcə config repodakı şablonu include edir
```

`.gitlab-ci.yml`-in bütün məzmunu budur:

```yaml
include:
  - project: 'ops/cronhub-exporter-config'
    ref: main
    file: 'ci/jobs-repo.yml'

variables:
  CRONHUB_ENGINE_PATH: ops/cronhub-exporter-config
```

Yəni pipeline məntiqi burada saxlanmır — config repoda bir dəfə düzəltdikdə
bütün jobs repolarına tətbiq olunur.

---

## 3. Serveri hazırlamaq (Ubuntu 24.04, internetsiz)

### 3.1. Paketləri hazırlayın

`vendor/packages/ubuntu-noble-amd64/` **artıq doldurulub** — 168 .deb faylı
(~107 MB) və `Packages` indeksi. Yəni bu addımı atlaya bilərsiniz.

Yenidən çəkmək lazım olsa, **internetli Ubuntu 24.04 maşınında**:

```bash
sudo ./deploy/fetch-offline-packages.sh
```

> Paketlər konkret buraxılışa bağlıdır. Ubuntu 22.04-də çəkilən .deb-lər
> 24.04 serverdə işləməyəcək — mütləq eyni buraxılışda çəkin.

### 3.2. Qovluğu serverə köçürün

```bash
# iş maşınınızda
cd ~
tar czf cronhub-config.tar.gz \
    --exclude='.git' --exclude='__pycache__' \
    cronhub-exporter-config

scp cronhub-config.tar.gz user@server:/tmp/
```

Serverdə:

```bash
cd /opt
sudo tar xzf /tmp/cronhub-config.tar.gz
cd /opt/cronhub-exporter-config
```

### 3.3. SSH açarlarını hazırlayın

**a) Serverin git-ə çıxışı** — server repodan özü çəkir, ona görə read-only
deploy key lazımdır:

```bash
sudo -u root ssh-keygen -t ed25519 -f /root/.ssh/cronhub_deploy -N ""
sudo cat /root/.ssh/cronhub_deploy.pub
```

Bu açarı GitLab-da `cronhub-exporter-files` layihəsinə əlavə edin:
**Settings → Repository → Deploy keys** (yazma icazəsi **verməyin**).

`/root/.ssh/config` faylına:

```
Host gitlab.example.com
    IdentityFile /root/.ssh/cronhub_deploy
    IdentitiesOnly yes
```

**b) Pipeline-ın serverə çıxışı** — CI ssh ilə girib bir komanda işlədəcək:

```bash
sudo useradd -m -s /bin/bash deploy
sudo mkdir -p /home/deploy/.ssh && sudo chmod 700 /home/deploy/.ssh
# iş maşınınızda yaratdığınız CI açarının public hissəsini bura yazın:
sudo nano /home/deploy/.ssh/authorized_keys
sudo chmod 600 /home/deploy/.ssh/authorized_keys
sudo chown -R deploy:deploy /home/deploy/.ssh
```

### 3.4. Quraşdırın

```bash
cd /opt/cronhub-exporter-config

sudo ./deploy/install.sh \
  --config-repo git@gitlab.example.com:ops/cronhub-exporter-files.git \
  --ref AvisSystem \
  --deploy-user deploy
```

Nə edir:

| addım | nə olur |
|---|---|
| paketlər | `vendor/`-u lokal apt reposu kimi qoşub `python3`, `git`, `cron`, `sudo`, `util-linux` quraşdırır — şəbəkəyə çıxmır |
| interpretator | ən uyğun `python3`-ü seçir (Ubuntu 24.04-də 3.12) |
| istifadəçi | `cronhub` sistem istifadəçisi (login yoxdur) |
| mühərrik | `vendor/wheels/`-dəki wheel-i `--no-index` ilə `/opt/cronhub/venv`-ə quraşdırır |
| repo | jobs reposunu **bare mirror** kimi `/etc/cronhub/repo.git`-ə çəkir |
| sudoers | `deploy` istifadəçisinə **yalnız** `cronhub-sync` üçün icazə verir |
| servis | `cronhub-exporter.service` → `:9105/metrics` |
| ilk deploy | `--ref` ilə verdiyiniz branch-i yerləşdirib `/etc/cron.d/cronhub` yaradır |

### Hər branch öz qovluğunda

Serverdə **checkout** yoxdur — branch dəyişdirilmir. Bunun əvəzinə hər branch
öz qovluğunu alır:

```
/etc/cronhub/
  repo.git/                              bare mirror (bir dəfə fetch, hamıya xidmət)
  branches/
    AvisSystem/
      releases/94bea67.../               açılmış ağac (.git yoxdur)
      releases/d38b701.../
      current -> releases/94bea67...     atomik symlink
    Haproxy/
      releases/...
      current -> ...
```

Cron sətirləri `<branch>/current/jobs/...` yoluna yazılır. Bundan iki nəticə
çıxır və hər ikisi məhz məqsəddir:

- **Branch heç vaxt işləyən job-un altından dəyişmir.** `Haproxy` deploy etmək
  `AvisSystem` cron sətrinin göstərdiyi faylı dəyişə bilməz — deməli **bir
  server eyni anda bir neçə branch-a xidmət edə bilər**.
- **Deploy atomikdir.** Yeni commit ayrıca `releases/<sha>` qovluğuna açılır,
  orada yoxlanılır, yalnız sonra `current` symlink-i `rename(2)` ilə yerini
  dəyişir. Deploy anında işə düşən job ya **bütöv** köhnə ağacı, ya **bütöv**
  yeni ağacı görür — heç vaxt yarımçıq yazılmış faylı. Yerində `git checkout`
  bunu təmin edə bilməzdi.

Branch əlavə etmək üçün sadəcə:

```bash
sudo cronhub-sync Haproxy
```

Qovluq yoxdursa yaradılır. Köhnə release-lər saxlanılır (default 5) — rollback
ucuz olsun deyə.

Sonra job-ların çağırdığı alətləri quraşdırın:

```bash
sudo ./deploy/install-job-tools.sh --oracle
```

Bu, `psql`, `redis-cli`, `jq`, `curl`, `wget`, `ping`, `ssh` və Oracle Instant
Client + `sqlplus` gətirir (Oracle zip-ləri `vendor/db-arsenal/`-dadır, şəbəkə
lazım deyil).

> Köhnə sistemdə bunları Dockerfile daşıyırdı. VM-də heç nə avtomatik
> quraşdırmır — bu addımı atlasanız hər `psql` job-u ilk gün
> `command not found` verəcək.

### 3.5. Yoxlayın

```bash
systemctl status cronhub-exporter
curl -s localhost:9105/metrics | head -20
curl -s localhost:9105/jobs | head -20
cat /etc/cron.d/cronhub
```

---

## 4. Sirləri qoymaq

Parollar **heç vaxt git-ə düşmür**. Serverdə:

```bash
sudo nano /etc/cronhub/cronhub.env
```

```bash
PGHOST=db01
PGPORT=5432
PGUSER=app_ro
PGPASSWORD=real-parol-burda
REDIS_HOST=redis01
```

```bash
sudo chown root:cronhub /etc/cronhub/cronhub.env
sudo chmod 640 /etc/cronhub/cronhub.env
```

Bu fayl hər job-un mühitinə yüklənir. `psql` bu dəyişənləri özü oxuyur, ona
görə job-un command-ı yalnız host və baza göstərir:

```json
"command": "psql -h db01 -d billing -t -A -c \"SELECT count(*) FROM subs\""
```

CI job-un command-ında parola oxşayan bir şey görsə xəbərdarlıq verir.

---

## 5. GitLab dəyişənləri

`cronhub-exporter-files` reposunda **Settings → CI/CD → Variables**:

| dəyişən | tip | dəyər | qeyd |
|---|---|---|---|
| `CRONHUB_PUSH_TOKEN` | masked | project access token | `write_repository` scope — pipeline `short_id`-ni geri push edir |
| `CRONHUB_SSH_KEY` | **File**, masked | CI-ın private açarı | `deploy` istifadəçisinin açarı |
| `CRONHUB_KNOWN_HOSTS` | **File** | `ssh-keyscan server-ip` çıxışı | |
| `CRONHUB_SSH_HOSTS_AvisSystem` | | `deploy@10.0.0.5` | bu branch hansı serverə gedir |
| `CRONHUB_SSH_HOSTS_Haproxy` | | `deploy@10.0.0.6` | ikinci sistem |

Bir neçə server üçün boşluqla ayırın: `deploy@10.0.0.5 deploy@10.0.0.6`

`CRONHUB_PUSH_TOKEN` üçün: **Settings → Access Tokens** → rol `Maintainer`,
scope `write_repository`. Branch qorunubsa, həmin token-in istifadəçisinə
push icazəsi verin.

`known_hosts`-u belə alın:

```bash
ssh-keyscan 10.0.0.5 > known_hosts.txt
```

### CI runner-də nə olmalıdır

Pipeline **docker image işlətmir** — shell runner-də işləyir. Runner
maşınında yalnız bunlar lazımdır:

```bash
sudo apt-get install -y git python3 python3-venv openssh-client
```

Mühərrik PyPI-dan da yüklənmir: config repo öz wheel-ini daşıyır, CI onu
`--no-index` ilə quraşdırır.

---

## 6. Job əlavə etmək (gündəlik iş)

```bash
cd ~/cronhub-exporter-files
git checkout AvisSystem
git pull

mkdir -p jobs/billing
cp jobs/_template.json jobs/billing/active-subscriptions.json
nano jobs/billing/active-subscriptions.json
```

```json
{
  "name": "Active subscriptions",
  "description": "Hazırda ödəniş edən abunəliklər",

  "cron": "*/10 * * * *",
  "type": "shell",
  "command": "psql -h db01 -d billing -t -A -c \"SELECT count(*) FROM subscriptions WHERE status = 'active'\"",
  "timeout": 120,

  "thresholds": { "red": 500, "yellow": 800, "direction": "below" },
  "labels": { "panelname": "Aktiv abunəliklər", "team": "billing" }
}
```

`short_id` və `$schema` **yazmayın** — pipeline özü doldurur.

Göndərmədən əvvəl lokal yoxlamaq (istəyə görə):

```bash
python3 -m venv .venv
.venv/bin/pip install --no-index /path/to/cronhub-exporter-config/vendor/wheels/cronhub-*.whl
.venv/bin/cronhub-validate jobs
.venv/bin/cronhub-run jobs/billing/active-subscriptions.json --stdout
```

Sonra:

```bash
git add jobs/billing/active-subscriptions.json
git commit -m "billing: aktiv abunəlik sayı"
git push
```

**Pipeline nə edir:**

1. `cronhub:validate` — cron sintaksisi, job tipi, label adları, regex,
   təkrar id/ad. Səhv varsa burada dayanır, serverə heç nə getmir.
2. `cronhub:normalize` — `short_id: 6` və düzgün `$schema` yolunu fayla yazır,
   `short-ids.json`-u yeniləyir, `[skip ci]` ilə geri push edir.
3. `cronhub:deploy` — `ssh deploy@10.0.0.5 sudo cronhub-sync AvisSystem <sha>`.

**Serverdə nə olur:**

1. `git fetch`
2. həmin commit-i **staging worktree**-də yoxlayır
3. yoxlama keçərsə canlı checkout-u irəli aparır
4. `/etc/cron.d/cronhub`-ı yenidən yazır
5. silinmiş job-ların `.prom` fayllarını təmizləyir

Bir-iki dəqiqədən sonra:

```bash
curl -s localhost:9105/metrics | grep active-subscriptions
```

---

## 7. Yeni sistem (branch) əlavə etmək

```bash
git checkout -b Haproxy
mkdir -p jobs/proxy
# jobs/proxy/backend-health.json yaradın
git add -A && git commit -m "haproxy: backend health"
git push -u origin Haproxy
```

GitLab-da `CRONHUB_SSH_HOSTS_Haproxy` dəyişənini əlavə edin.

**Ayrı serverə qoyursunuzsa** (bir dəfəlik):

```bash
sudo ./deploy/install.sh \
  --config-repo git@gitlab.example.com:ops/cronhub-exporter-files.git \
  --ref Haproxy \
  --deploy-user deploy
```

**Eyni serverə qoyursunuzsa** — bir komanda kifayətdir:

```bash
sudo cronhub-sync Haproxy
```

Qovluq (`/etc/cronhub/branches/Haproxy/`) yoxdursa yaradılır, branch oraya
yerləşdirilir, `AvisSystem` isə toxunulmadan işləməyə davam edir. Crontab hər
iki branch-in joblarını əhatə edir.

Metriklərdə fərq label ilə görünür — eyni adlı job iki branch-də ola bilər:

```
cronhub_job_value{job_id="infra.disk-usage",branch="AvisSystem",...} 42
cronhub_job_value{job_id="infra.disk-usage",branch="Haproxy",...}    77
```

Dəyişən təyin edilməyən branch **deploy olunmur** — sadəcə validate keçir.
Yarımçıq işi branch-də saxlamaq üçün rahatdır.

### Branch-i serverdən çıxarmaq

```bash
sudo rm -rf /etc/cronhub/branches/Haproxy
sudo cronhub-render
```

`cronhub-render` crontab-ı yenidən yazır və həmin branch-in `.prom`
fayllarını təmizləyir — Prometheus-da seriyalar dayanır.

---

## 8. Job-u dayandırmaq / silmək

**Müvəqqəti dayandırmaq** — faylı saxlayaraq:

```json
"enabled": false
```

Cron yazısı silinir, metrik ixracı dayanır, amma tarixçə git-də qalır.
`cronhub_job_enabled` 0 olur — beləcə "qəsdən söndürülüb" ilə "sınıb" bir-birinə
qarışmır.

**Tamam silmək:**

```bash
git rm jobs/billing/active-subscriptions.json
git commit -m "retire active subscriptions" && git push
```

Sync həm cron yazısını, həm `.prom` faylını silir — Prometheus-da seriya
dayanır, dashboard-da asılı panel qalmır.

---

## 9. Geri qaytarmaq (rollback)

**Adi yol** — commit-i revert edib push edin.

**Tez yol** — GitLab-da `cronhub:rollback` job-unu əl ilə işə salın,
`ROLLBACK_SHA` dəyişəni ilə.

**Serverdə birbaşa:**

```bash
sudo cronhub-sync AvisSystem <yaxşı-sha>
```

Hər uğurlu deploy sonunda geri qayıtmaq üçün komandanı özü yazır. Köhnə
release-lər qovluqda durduğu üçün rollback sadəcə symlink-in geri
çevrilməsidir — yenidən yükləmə yoxdur:

```bash
ls /etc/cronhub/branches/AvisSystem/releases/
```

Prometheus-da hansı qutunun nə işlətdiyi görünür:

```
cronhub_deploy_timestamp_seconds{branch="AvisSystem",sha="..."}
cronhub_deploy_success{branch="AvisSystem"} 1
```

Diqqət: `cronhub-sync` başqa branch-ə aid sha-nı **qəbul etmir**. Səhvən
`Haproxy` commit-ini `AvisSystem`-ə deploy etmək cəhdi rədd olunur — əks halda
o joblar yanlış branch label-ı ilə işləyərdi.

---

## 10. Prometheus və Grafana

Prometheus konfiqinə:

```yaml
scrape_configs:
  - job_name: cronhub
    static_configs:
      - targets: ['10.0.0.5:9105', '10.0.0.6:9105']
```

Grafana dashboard-u `grafana/cronhub-dashboard.json`-dadır (metrik adları
köhnə sistemlə eynidir, panelləriniz işləməyə davam edir).

Sistemə görə filtr: `cronhub_job_value{branch="AvisSystem"}`
Template dəyişəni: `label_values(cronhub_job_info, branch)`

### Faydalı alert-lər

```yaml
- alert: CronhubJobFailing
  expr: cronhub_job_success == 0
  for: 15m

- alert: CronhubJobNeverRan
  expr: cronhub_job_enabled == 1 unless on(job_id) cronhub_job_success
  for: 1h

- alert: CronhubJobStale
  expr: time() - cronhub_job_last_run_timestamp_seconds > 86400
  for: 30m

- alert: CronhubDeployFailed
  expr: cronhub_deploy_success == 0

- alert: CronhubConfigBroken
  expr: cronhub_config_load_errors > 0
```

`CronhubJobNeverRan` xüsusilə vacibdir: scheduler olmadığı üçün "cədvəldə var
amma heç vaxt işləməyib" halını yalnız bu tutur.

---

## 11. Köhnə UI-dan miqrasiya

Köhnə tətbiq hələ işləyirsə, admin kimi:

```bash
curl -sS -b "$COOKIE" https://cronhub.example.com/admin/export/jobs.json -o export.json

cronhub-migrate export.json ~/cronhub-exporter-files/jobs
```

Hər job-un **`id`-si olduğu kimi saxlanılır**. Grafana panelləri və alert-lər
`job_id`-yə bağlı olduğu üçün bu, "heç kimin fərqinə varmadığı miqrasiya" ilə
"bütün panellərin sıfırlanması" arasındakı fərqdir.

Mövcud `short_id`-lər də oxunub `short-ids.json`-a köçürülür — yenidən
nömrələnmir, yeni joblar ən böyük nömrədən sonra davam edir.

Nəyi ata bilməyəcəyini hesabatda göstərir:
- `retention_days` — tarixçəni artıq Prometheus saxlayır
- `created_at` — git tarixçəsi bunu qeyd edir
- `tenant` — yerinə `branch` gəlib, o da git branch-ından müəyyənləşir

---

## 12. Faydalı komandalar (serverdə)

```bash
# hansı branch-lər və joblar var
curl -s localhost:9105/jobs | jq

# bu maşında hansı branch-lər yerləşdirilib
ls /etc/cronhub/branches/

# hansı commit işləyir
readlink /etc/cronhub/branches/AvisSystem/current
cat /var/lib/cronhub/current-sha.AvisSystem

# bir job-un logu  (log adı: <branch>.<job-id>.log)
tail -f /var/log/cronhub/AvisSystem.billing.active-subscriptions.log

# bir job-u əl ilə işlətmək (cron gözləmədən)
sudo -u cronhub /opt/cronhub/venv/bin/cronhub-run --branch AvisSystem \
  /etc/cronhub/branches/AvisSystem/current/jobs/billing/active-subscriptions.json --stdout

# konfiqi yoxlamaq
cronhub-validate /etc/cronhub/branches/AvisSystem/current/jobs

# əl ilə deploy / branch əlavə etmək
sudo cronhub-sync AvisSystem
sudo cronhub-sync Haproxy

# crontab-ı yenidən generasiya etmək (heç nə çəkmədən)
sudo cronhub-render
```

### Serverdəki yollar

| yol | nədir |
|---|---|
| `/opt/cronhub/venv` | mühərrik |
| `/etc/cronhub/repo.git` | jobs reposunun bare mirror-u |
| `/etc/cronhub/branches/<branch>/current` | həmin branch-in canlı ağacı (symlink) |
| `/etc/cronhub/branches/<branch>/releases/` | son 5 release, rollback üçün |
| `/etc/cronhub/cronhub.env` | sirlər, `0640`, git-də **yox** |
| `/etc/cron.d/cronhub` | generasiya olunur — əl ilə redaktə növbəti deploy-da silinir |
| `/var/lib/cronhub/textfile/<branch>/` | hər job üçün bir `.prom` |
| `/var/lib/cronhub/locks/` | `<branch>.<job-id>.lock` |
| `/var/log/cronhub/` | `<branch>.<job-id>.log`, gündəlik rotasiya |

---

## 13. Problem həlli

**Pipeline `Unable to locate package` verir**
Serverdə `vendor/packages/ubuntu-noble-amd64/Packages` faylı yoxdur.
İnternetli 24.04 maşınında `fetch-offline-packages.sh` yenidən işlədin.

**`cronhub-sync` "sync failed" deyir**
Bu **qəsdən** belədir — commit yoxlamadan keçməyib və maşın köhnə cədvəli
saxlayır. Səbəbi çıxışda yazılır. Prometheus-da `cronhub_deploy_success 0`
görünür.

**Job işləyir, amma metrik yoxdur**
`"metrics_enabled": false` olub-olmadığına baxın. Sonra loga:
`tail /var/log/cronhub/<job-id>.log`

**Metrik köhnəlib, yenilənmir**
Job özündən uzun çəkir və `flock` növbəti işə düşmələri buraxır.
`cronhub_job_last_run_timestamp_seconds` bunu göstərir. `timeout`-u
cədvəl intervalından qısa edin.

**`command not found` (psql, sqlplus)**
`install-job-tools.sh` işlədilməyib. Oracle üçün `--oracle` bayrağı ilə.

**Mühərrik kodunu dəyişdim, amma serverdə köhnə davranış qalıb**
`vendor/wheels/`-dəki wheel köhnədir. `install.sh` bunu görüb xəbərdarlıq
verir. Ya wheel-i yenidən yığın, ya da `--from-source` ilə quraşdırın.

**Pipeline `short_id`-ni push edə bilmir**
`CRONHUB_PUSH_TOKEN` yoxdur, vaxtı keçib, ya da branch qorunub və token-in
istifadəçisinin push icazəsi yoxdur.

**Serverdə `apt update` xəta verir**
`install.sh` `/etc/apt/sources.list.d/cronhub-offline.list` faylı yaradır və
o, `/opt/cronhub-exporter-config/vendor/...` qovluğunu göstərir. Həmin
qovluğu silsəniz apt həmin mənbəni tapa bilməyəcək. Ya qovluğu yerində
saxlayın, ya da quraşdırmadan sonra faylı silin:

```bash
sudo rm /etc/apt/sources.list.d/cronhub-offline.list
```

Növbəti dəfə `install.sh` işlədəndə yenidən yaradılır.

---

## 14. Yekun yoxlama siyahısı

- [ ] `cronhub-exporter-config` GitLab-a push edilib
- [ ] `cronhub-exporter-files` yaradılıb, ilk branch push edilib
- [ ] Serverdə read-only deploy key var, `/root/.ssh/config` yazılıb
- [ ] `deploy` istifadəçisi və onun `authorized_keys`-i var
- [ ] `install.sh` işlədilib, `systemctl status cronhub-exporter` aktiv
- [ ] `install-job-tools.sh --oracle` işlədilib, `psql --version` cavab verir
- [ ] `/etc/cronhub/cronhub.env` doldurulub, `0640`, `root:cronhub`
- [ ] GitLab dəyişənləri qoyulub (5 ədəd)
- [ ] CI runner-də `git`, `python3`, `python3-venv`, `ssh` var
- [ ] Prometheus `:9105`-i scrape edir
- [ ] Test job əlavə edilib, pipeline yaşıl, metrik görünür
