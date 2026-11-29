# Jaadu IT Service Desk — Operations Runbook

> **Internal use only — IT Department**
> Last updated: November 2026

This runbook is used by the IT Service Desk team to handle common employee issues consistently and efficiently.

---

## 1. Ticket Priority Levels

| Priority | Label | Definition | Response SLA | Resolution SLA |
|---|---|---|---|---|
| **P1** | Critical | Company-wide outage or active security incident | 15 minutes | 4 hours |
| **P2** | High | A team or department is fully blocked, no workaround exists | 1 hour | 8 hours |
| **P3** | Medium | Individual user blocked or degraded, limited workaround available | 4 hours | 2 business days |
| **P4** | Low | Standard request, information query, or non-urgent issue | 1 business day | 5 business days |

For P1 incidents, **immediately page the on-call engineer** via the `#incidents` Slack channel and email `oncall@jaadu.com`.

---

## 2. Email Troubleshooting

### Symptoms
- User cannot send or receive emails.
- Emails are stuck in the Outbox.
- User reports Outlook not loading or crashing.

### Diagnosis Steps
1. **Is it one user or many?**
   - Check `status.microsoft.com` for any active Microsoft 365 outage.
   - Check the `#it-alerts` Slack channel for any internal alerts.
   - If multiple users are affected → escalate as **P1 or P2** immediately. Do not ask each user to reinstall.

2. **If it is a single user:**
   - Ask the user to sign out of Outlook and sign back in.
   - Verify mailbox quota: Admin portal → Users → check mailbox storage.
   - Ask the user to test via **Outlook Web Access (OWA)** at `outlook.office.com` to isolate the issue.
   - If OWA works but the desktop app doesn't → repair or reinstall the desktop Outlook client.
   - Check whether the user's password has expired (see Identity Portal → User Management).

3. **If the issue persists:**
   - Collect the Outlook diagnostic log: File → Office Account → Diagnostics.
   - Escalate to Tier 2 with the log file attached.

---

## 3. VPN Connectivity Issues

### Symptoms
- VPN client throws an authentication error.
- VPN connects but internal resources are unreachable.
- VPN client crashes or won't launch.

### Diagnosis Steps
1. Confirm the user has internet connectivity without VPN (ask them to open `google.com`).
2. Confirm MFA is functioning (ask the user to log into `identity.jaadu.internal`).
3. Ask the user to restart the VPN client completely (not just disconnect — fully quit and reopen).
4. Ask the user to try a **different corporate gateway** from the VPN client dropdown.
5. Check if the user's password has expired (expired passwords cause silent VPN auth failure).
6. If the user is on a **personal device**, confirm that the Jaadu device certificate is installed.
7. If none of the above resolves it → collect the VPN client logs and escalate to Tier 2.

### Do Not
- Tell the user to disable their firewall or antivirus.
- Tell the user to run the VPN as Administrator unless specifically instructed by Tier 2.

---

## 4. Password Reset Requests

### Self-Service (Preferred)
Direct the user to `identity.jaadu.internal` → "Forgot Password". This requires a working MFA device.

### Agent-Assisted Reset
1. Verify the user's identity: ask for their **employee ID** and **manager's name**.
2. Cross-reference with the HR system before proceeding.
3. Initiate a password reset from the Admin Identity Portal → Users → [username] → Reset Password.
4. Send a temporary password to the user's **personal email on file** (never to a shared inbox).
5. Instruct the user to change the temporary password immediately on next login.
6. Log the reset in the ticket with the agent's name and timestamp.

### Account Lockout
- Accounts unlock automatically after **15 minutes**.
- If the user cannot wait, perform an immediate unlock from the Admin Identity Portal.
- Advise the user to clear saved/cached passwords in their browser and OS before retrying.

---

## 5. MFA Issues

### User Lost Their MFA Device
1. Verify identity (employee ID + manager name, as above).
2. In the Admin Identity Portal → Users → [username] → MFA → **Disable MFA temporarily**.
3. Instruct the user to log in and immediately re-enrol MFA at `identity.jaadu.internal/mfa`.
4. Re-enable MFA enforcement on the account after confirmed re-enrolment.
5. Log all steps taken in the ticket.

### MFA App Not Generating Codes
- Ask the user to check their phone's **date and time** — TOTP codes fail if the clock is wrong. Enable automatic time sync.
- Ask the user to try refreshing the code (wait for the next 30-second cycle).
- If still failing, perform an MFA reset as above.

---

## 6. Laptop Performance Issues

### Symptoms
- Laptop running slowly, freezing, or overheating.
- Applications take a long time to open.
- Fan running loudly all the time.

### Diagnosis Steps
1. Ask the user to open **Task Manager** (Windows: `Ctrl+Shift+Esc`) and check:
   - CPU usage: if consistently above 90%, ask which process is consuming it.
   - Memory usage: if above 85%, check for memory leaks.
   - Disk usage: if at 100%, check for pending OS updates or antivirus scans.
2. Ask the user to check **available storage**: less than 10GB free causes severe slowdowns.
3. Check for **pending Windows Updates** — many slow devices just need a restart after updates.
4. Check the **endpoint security scan status** — an active full scan can consume significant resources.
5. Ask the user to restart the device (many users have weeks of uptime).

### Escalate If
- Hardware diagnostics report disk or RAM failure.
- The device repeatedly shuts down unexpectedly.
- The device is older than 4 years and cannot be remediated through software.

### Do Not
- Disable the endpoint security agent as a troubleshooting shortcut. This violates security policy.

---

## 7. Software Installation Requests

### For Software in the Software Portal
Instruct the user to open the **Jaadu Software Portal** at `portal.jaadu.internal` and install the software directly. No ticket needed.

### For Software Not in the Portal
1. Raise a ticket on behalf of the user.
2. Confirm that the user's **manager has approved** the request (ask for a manager email/message as evidence).
3. Assign the ticket to the **IT Security team** for compliance review.
4. SLA for review: **5 business days**.
5. Inform the user of the expected timeline and update them when the decision is made.

---

## 8. New Employee Onboarding — IT Checklist

Complete this checklist for every new joiner **before Day 1**:

- [ ] Create user account in Active Directory / Azure AD
- [ ] Assign Microsoft 365 licence (E3 or E5 depending on role)
- [ ] Add user to department security groups and Teams channels
- [ ] Configure company email and set up email signature template
- [ ] Pre-configure company laptop with standard image
- [ ] Enrol device in Intune MDM
- [ ] Ship or hand over laptop with charger and IT quick-start guide
- [ ] Send welcome email with VPN client download link, Software Portal URL, and IT helpdesk contacts
- [ ] Schedule 15-minute IT onboarding call for Day 1

---

## 9. Offboarding — IT Checklist

Complete this checklist **on the last day** of a departing employee:

- [ ] Disable user account in Active Directory / Azure AD (do not delete — retain for 90 days)
- [ ] Revoke all active MFA devices and sessions
- [ ] Transfer mailbox ownership or set auto-reply as directed by manager
- [ ] Remove from all security groups and shared drives
- [ ] Retrieve company laptop, mobile, and any other devices
- [ ] Wipe and re-image the retrieved laptop
- [ ] Revoke VPN certificates
- [ ] Log completion in the offboarding ticket with timestamps

---

## 10. Escalation Contacts

| Team | Contact | Use For |
|---|---|---|
| IT Service Desk (Tier 1) | `helpdesk@jaadu.com` | First point of contact for all issues |
| IT Infrastructure (Tier 2) | `infra@jaadu.com` | Network, VPN, server, and device escalations |
| IT Security | `security@jaadu.com` | Security incidents, phishing, compliance |
| Microsoft 365 Admin | `m365admin@jaadu.com` | Email, Teams, SharePoint issues |
| On-Call Engineer (P1 only) | `oncall@jaadu.com` / Slack `#incidents` | Active outages and critical incidents |
| HR (for identity verification) | `hr@jaadu.com` | Confirm employee identity for sensitive resets |
