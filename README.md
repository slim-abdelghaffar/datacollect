# NEXTSTEP DataCollect

Plateforme web qui se connecte au vCenter du datacenter DX, collecte toutes les VM et les regroupe par projet (récapitulatif « Data Collect »), puis les valorise avec la Price List NEXTSTEP pour produire le BOM.

## Lancement

1. Connecter le VPN.
2. Double-cliquer sur `run.bat` (ou lancer `python app.py`).
3. Ouvrir http://127.0.0.1:8080 et se connecter avec ses identifiants vCenter (`prenom.nom@vsphere.local` ou `DOMAINE\login`).

Le bouton **Explorer en mode démo** permet de tester sans VPN, avec des données fictives.

## Fonctionnement

| Élément | Détail |
|---|---|
| Collecte | pyVmomi + PropertyCollector : une seule passe pour toutes les VM (vCPU, RAM, disques et datastores, date de création, OS, IP, hôte, cluster, dossier, resource pool, snapshots, attributs personnalisés). Tags lus via l'API REST vCenter. |
| Projet | Choix du regroupement dans la barre du haut : tag (par ex. catégorie *Client* ou *Projet*), attribut personnalisé, dossier, resource pool, vApp, cluster ou préfixe du nom. |
| Tarification | Lue directement dans le fichier `NEXTSTEP PRICE LIST*.xlsx` du dossier. Trois modèles : VPC à la carte, VPC packs, VDC. Le tier disque (NVME, SSD, SAS ou NL-SAS) est déduit du nom du datastore et reste modifiable. |
| Options | VM éteintes et templates (facturés ou non), sauvegarde par VM, support 24x7, frais de création, remise, TVA. |
| Export | Excel aux couleurs NEXTSTEP : récapitulatif des projets, Data Collect par VM, BOM. Impression / PDF depuis l'écran BOM. |

## Sites vCenter

À la connexion, choisir le **site vCenter** et connecter **le VPN de ce site** :

| Site | Adresse |
|---|---|
| Datacenter DX | https://192.168.99.100/ui/ |
| Site 2 | https://192.168.94.100/ui/ |

« Autre adresse… » permet de saisir un autre vCenter. Les libellés se modifient dans `app.py` (`VCENTER_SITES`). Les dates de création saisies sont enregistrées séparément pour chaque vCenter.

Script de vérification des dates sur le site 2 :
`powershell -ExecutionPolicy Bypass -File .\scripts\Verifier-DateCreation-vCenter.ps1 -Server 192.168.94.100`

## Red Hat OpenShift

À la connexion, choisir **Red Hat OpenShift**, puis le site et le mode d'authentification.

| Site | Console | API | OAuth |
|---|---|---|---|
| Site 1 (OVE) | vdc-rh.nextstep-it.com | api.ove-tt.nextstep-it.com:6443 | oauth-rh.nextstep-it.com |
| Site 2 (DX) | vdc-rh-02.nextstep-it.com | api.prod-cluster-dx.nextstep-it.com:6443 | oauth-vdc02.nextstep-it.com |

L'URL de l'API est relue sur la console publique à chaque connexion.

- **Compte LOCAL** : identifiant et mot de passe, comme `oc login -u -p`, via le fournisseur `LOCAL`.
- **SSO Authfort (OTP)** :
  1. « Ouvrir la connexion SSO » ouvre la page OpenShift avec le fournisseur `SSO`.
  2. On s'authentifie sur Authfort avec le code OTP.
  3. Sur « Display Token », on copie la commande `oc login --token=… --server=…` et on la colle dans DataCollect.

La collecte porte sur les VM OpenShift Virtualization (KubeVirt) :
- **vCPU et RAM** : lus sur l'instance en cours, sinon sur le type d'instance, sinon sur la définition de la VM.
- **Disques** : PVC ou DataVolume, avec la classe de stockage.
- **Date de création** : `creationTimestamp`.
- **Autres** : IP, nœud, OS (guest agent), snapshots et labels.
- **Projet** : le namespace.

Le BOM utilise les SKU de l'onglet **IAAS Redhat** de la price list (`NSVPC-RH-*`, `NSVDC-RH-*`, `NS-vDisk-*-RH`).

**Lecture seule** : le module `openshift_collector.py` n'envoie que des requêtes HTTP GET.

## Dates de création exactes (vCenter)

Ordre de priorité :

1. **Date saisie ou importée dans DataCollect**, la date de référence pour la facturation. Elle est enregistrée de façon permanente dans `data/dates_creation.json`, par vCenter et par UUID de VM. **Sauvegardez ce fichier.**
2. `config.createDate` de vCenter (vSphere 6.7 et plus, VM créées après la mise à jour).
3. Un attribut personnalisé vCenter dont le nom contient « Date de création », « Creation date », « Created », « Mise en service » ou « Déploiement ». Format JJ/MM/AAAA ou AAAA-MM-JJ.
4. Les événements vCenter (création, clonage, déploiement, enregistrement, attribution d'UUID), dans la limite de la rétention des événements (30 jours par défaut).
5. Une **estimation** affichée « ≈ … à confirmer » : la plus ancienne date des fichiers de la VM sur le datastore. Elle est calculée en arrière-plan.

Pour compléter les dates manquantes :

- **Inventaire VM** → filtre **« Dates à confirmer »** :
  1. « Télécharger la liste à compléter » produit un Excel avec une ligne par VM.
  2. Remplir la colonne F « Date de création exacte » et la colonne G « Remarque / justificatif ».
  3. « Importer les dates » rapproche les lignes par UUID, sinon par nom de VM.
- **Fiche d'une VM** : saisir la date et le justificatif, puis « Enregistrer ». Le bouton « Retirer » revient à la date fournie par vCenter.

Conseil : dans vCenter, augmenter la rétention des événements (Configurer → Paramètres → Général → Base de données) pour que les futures VM gardent leur date réelle.

## Envoi par e-mail

- **Export Data Collect** ouvre un aperçu : on vérifie les lignes, on choisit les colonnes, puis on clique sur **Télécharger** ou on saisit l'adresse et on clique sur **Envoyer le fichier**.
- Menu **Envoi par e-mail** :
  - **Serveur SMTP** : à configurer une fois, puis bouton « Tester ».
  - **Envoi automatique chaque mois** : destinataires, projets, jour et heure (le 1er à 8 h par défaut). Le fichier est envoyé sans IP, VLAN ni date de création (modifiable).
- L'envoi automatique recollecte vCenter avec le compte connecté au moment de la planification. Ce compte est mémorisé chiffré (DPAPI Windows) dans `data/comptes_auto.json`.
- Conditions : l'application doit tourner (`run.bat`) et le VPN doit être connecté. Si le PC était éteint le 1er, l'envoi est fait au démarrage suivant. En cas d'échec, l'application réessaie toutes les heures.
- Fichiers : `data/mail.json` (SMTP), `data/schedules.json` (planifications), `data/envois.json` (historique).

## Sécurité

- Les identifiants restent uniquement en mémoire du serveur, le temps de la session. Ils ne sont jamais écrits sur disque.
- Le serveur écoute seulement sur `127.0.0.1`.
- Le certificat auto-signé du vCenter est accepté (pas de vérification TLS).
