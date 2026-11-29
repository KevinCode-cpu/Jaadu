# Jaadu Company — Internal IT Handbook

> **Confidential — For internal use only.**
> Last updated: November 2026 | Maintained by: IT Department

---

## 1. VPN Access

All employees working remotely or outside a Jaadu office must connect to the company VPN before accessing any internal systems, internal applications, or shared network drives.

### How to Install the VPN Client
1. Open the **Jaadu Software Portal** at `portal.jaadu.internal` from any company device.
2. Search for **"Jaadu Secure VPN"** and click **Install**.
3. Wait for the installation to complete, then launch the client.

### How to Connect
1. Open the Jaadu Secure VPN client.
2. Sign in using your **company email** (e.g., `yourname@jaadu.com`) and your **company password**.
3. Complete **Multi-Factor Authentication (MFA)** when prompted.
4. Select the **nearest corporate gateway** from the dropdown list.
5. Click **Connect**. The status indicator will turn green when connected.

### Troubleshooting VPN
- If the connection fails, first verify your internet is working (open any public website).
- Restart the VPN client and try again.
- Try a different corporate gateway from the list.
- **Never disable** endpoint security software, antivirus, or the firewall to fix a VPN issue.
- If the problem persists after three attempts, raise a ticket at `helpdesk.jaadu.internal` and attach a screenshot of the error.

---

## 2. Password Policy

### Password Requirements
- Minimum length: **14 characters**
- Must include at least one uppercase letter, one lowercase letter, one number, and one special character.
- Passwords must not contain your name, email address, or the word "Jaadu".
- Passwords expire every **90 days**. You will receive reminder emails 14 days and 3 days before expiry.

### How to Reset Your Password (Self-Service)
1. Go to the **Identity Portal** at `identity.jaadu.internal`.
2. Click **"Forgot Password"** on the login page.
3. Verify your identity using your registered MFA device.
4. Enter and confirm your new password.
5. The change takes effect immediately across all company systems.

### Account Lockout
- After **5 consecutive failed login attempts**, your account will be locked for 15 minutes automatically.
- If you are still locked out after 15 minutes, contact the IT Service Desk.

### Important Rules
- **Never share your password** with anyone, including IT support staff. IT will never ask for your password.
- **Never reuse** any of your last 10 passwords.
- Do not write passwords in notebooks, sticky notes, or unencrypted documents.
- Use the company-approved **Password Manager** (available in the Software Portal) to store credentials securely.

---

## 3. Multi-Factor Authentication (MFA)

MFA is **mandatory** for all Jaadu employees. It is required to access:
- Company email and calendar
- VPN
- Cloud administration tools
- HR and payroll systems
- All web-based internal applications

### Approved MFA Methods
| Method | How to Set Up |
|---|---|
| **Jaadu Authenticator App** (preferred) | Download from Software Portal → scan QR code at `identity.jaadu.internal/mfa` |
| **Hardware Security Key (FIDO2)** | Register at `identity.jaadu.internal/mfa` → plug in key and follow prompts |
| **SMS OTP** | Only for account recovery — not recommended as a primary method |

### How to Enrol MFA (New Employees)
1. On your first login, you will automatically be redirected to MFA enrolment.
2. Download the **Jaadu Authenticator App** from the Software Portal on your phone.
3. Scan the QR code shown on screen.
4. Enter the 6-digit code from the app to confirm enrolment.

### Lost MFA Device
If you lose your phone or hardware key, contact the IT Service Desk immediately at `helpdesk.jaadu.internal` or call **+91-XXXX-XXXXXX**. Provide your employee ID and manager's name. IT will temporarily disable MFA while you re-enrol on a new device.

---

## 4. Software Installation

### Company-Approved Software
All approved business software is listed in the **Jaadu Software Portal** (`portal.jaadu.internal`). Employees may install any software listed there without requesting approval.

**Examples of pre-approved software:**
- Microsoft 365 (Word, Excel, PowerPoint, Teams, Outlook)
- Google Chrome / Mozilla Firefox
- Zoom
- Slack
- VS Code
- Jaadu Internal Tools Suite

### Requesting New Software
1. If the software you need is **not in the Portal**, submit a request via `helpdesk.jaadu.internal`.
2. Include: software name, version, vendor website, and business justification.
3. Your **manager must approve** the request before IT will process it.
4. IT Security will review the software for compliance. This takes up to **5 business days**.
5. If approved, the software will be added to the Portal for installation.

### Rules
- **Do not install software** from personal email, USB drives, or external websites without IT approval.
- Administrator (admin) rights are **not granted** to employees simply for the purpose of installing unapproved applications.
- Unlicensed or pirated software is strictly prohibited and may result in disciplinary action.

---

## 5. New Employee Device Setup

All new employees receive a pre-configured company laptop from IT before or on their first day.

### First-Time Setup Checklist
1. Power on your laptop and connect to your home internet or mobile hotspot.
2. Sign in with your **company email** provided by HR onboarding.
3. The device will automatically download the latest security policies (this can take up to 10 minutes).
4. Complete **MFA enrolment** when prompted (see Section 3).
5. Connect to the **Jaadu Secure VPN** (see Section 1) to access internal resources.
6. Open the **Software Portal** to install any additional tools you need.
7. If you do not receive a device by Day 1, contact `helpdesk.jaadu.internal` immediately.

### Device Care Policy
- Company laptops must not be used by family members or friends.
- Do not sticker, modify, or physically alter the device without IT approval.
- Always lock your screen (`Win + L` on Windows, `Cmd + Ctrl + Q` on Mac) when stepping away.

---

## 6. Lost or Stolen Device

**Act immediately if your company device is lost or stolen.**

1. Call the **IT Service Desk** at **+91-XXXX-XXXXXX** (available 24/7 for emergencies).
2. Also notify your **direct manager** as soon as possible.
3. File a police report if the device was stolen — provide a copy to IT.
4. Provide IT with: the device **asset tag** (a sticker on the bottom of the laptop), last known location, and when it went missing.
5. IT will remotely **lock and wipe** the device to protect company data.
6. **Do not attempt** to track or recover the device yourself.

---

## 7. Email and Communication

### Company Email
All employees are assigned a company email at `@jaadu.com`. This account is managed through **Microsoft 365**.

### Rules for Company Email
- Use your company email **only for business purposes**.
- Do not forward company emails to personal email accounts (Gmail, Yahoo, etc.).
- Do not click links or download attachments from unexpected or suspicious emails.
- Report suspicious emails to `security@jaadu.com` using the **"Report Phishing"** button in Outlook.

### Microsoft Teams
Microsoft Teams is the primary tool for instant messaging, video calls, and team collaboration at Jaadu. All employees must have Teams installed and notifications enabled during working hours.

---

## 8. Security Policies

### Acceptable Use
Company devices, networks, and software may only be used for legitimate business activities. Personal use should be minimal and must not interfere with work.

### Prohibited Activities
- Accessing inappropriate, illegal, or harmful content.
- Installing unauthorised software or games.
- Sharing company data with external parties without explicit approval.
- Attempting to bypass security controls, firewalls, or access restrictions.

### Data Classification
| Level | Description | Examples |
|---|---|---|
| **Public** | Safe to share externally | Marketing materials, public website content |
| **Internal** | For employees only | Internal wikis, process docs |
| **Confidential** | Restricted access | Customer data, financial reports |
| **Restricted** | Highest protection | Passwords, encryption keys, legal documents |

Always handle data according to its classification. If unsure, treat it as Confidential.

### Reporting a Security Incident
If you suspect a security incident (phishing, ransomware, unauthorised access), report it **immediately** to `security@jaadu.com` or call **+91-XXXX-XXXXXX**. Do not try to fix it yourself — shut down the affected device if necessary and wait for IT Security.

---

## 9. IT Support Contact Information

| Channel | Details | Hours |
|---|---|---|
| **Self-Service Portal** | `helpdesk.jaadu.internal` | 24/7 |
| **Email** | `helpdesk@jaadu.com` | 24/7 (responses during business hours) |
| **Phone** | +91-XXXX-XXXXXX | Mon–Fri, 9 AM – 7 PM IST |
| **Emergency (P1)** | +91-XXXX-XXXXXX (press 1) | 24/7 |
| **Security Incidents** | `security@jaadu.com` | 24/7 |
