from fastapi import FastAPI, APIRouter, HTTPException, Request, Response, Depends, Cookie
from fastapi.responses import RedirectResponse, JSONResponse
from dotenv import load_dotenv
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
import os
import logging
from pathlib import Path
from pydantic import BaseModel, Field
from typing import List, Optional, Dict, Any
import uuid
from datetime import datetime, timezone, timedelta
import httpx
import json

# Google Calendar imports
from google.auth.transport.requests import Request as GoogleRequest
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from google_auth_oauthlib.flow import Flow

# Microsoft Graph imports
from msal import ConfidentialClientApplication
import requests

# Load environment variables
ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / '.env')

# MongoDB connection
mongo_url = os.environ['MONGO_URL']
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ['DB_NAME']]

# Create the main app
app = FastAPI(title="Calendar Bridge - Multi-Account Calendar Aggregation")

# Add session middleware
app.add_middleware(SessionMiddleware, secret_key=os.environ.get('SESSION_SECRET_KEY', 'fallback-secret-key'))

# Create a router with the /api prefix
api_router = APIRouter(prefix="/api")

# Configure logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Pydantic Models
class User(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    emergent_user_id: str
    email: str
    name: str
    picture: Optional[str] = None
    session_token: str
    expires_at: datetime
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class ConnectedAccount(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    account_type: str  # 'google' or 'microsoft'
    account_email: str
    account_name: str
    access_token: str
    refresh_token: Optional[str] = None
    expires_at: datetime
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class CalendarEvent(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    external_id: str
    user_id: str
    account_id: str
    account_type: str
    title: str
    description: Optional[str] = None
    start_time: datetime
    end_time: datetime
    location: Optional[str] = None
    attendees: List[str] = []
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

class Alert(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    account_id: str
    event_id: str
    alert_time: datetime
    message: str
    is_sent: bool = False
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))

# Authentication Helper Functions
async def get_current_user(request: Request) -> Optional[User]:
    """Get current authenticated user from session"""
    session_token = request.cookies.get("session_token")
    if not session_token:
        return None
    
    user_doc = await db.users.find_one({"session_token": session_token})
    if not user_doc:
        return None
    
    user = User(**user_doc)
    
    # Check if session is expired
    if user.expires_at < datetime.now(timezone.utc):
        return None
    
    return user

async def require_auth(request: Request) -> User:
    """Dependency that requires authentication"""
    user = await get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user

# Emergent Auth Endpoints
@api_router.post("/auth/session")
async def create_session(request: Request, response: Response):
    """Process Emergent auth session_id and create user session"""
    body = await request.json()
    session_id = body.get("session_id")
    
    if not session_id:
        raise HTTPException(status_code=400, detail="session_id required")
    
    # Call Emergent auth service
    async with httpx.AsyncClient() as client:
        auth_response = await client.get(
            "https://demobackend.emergentagent.com/auth/v1/env/oauth/session-data",
            headers={"X-Session-ID": session_id}
        )
        
        if auth_response.status_code != 200:
            raise HTTPException(status_code=400, detail="Invalid session_id")
        
        auth_data = auth_response.json()
    
    # Check if user exists
    existing_user = await db.users.find_one({"emergent_user_id": auth_data["id"]})
    
    if existing_user:
        # Update existing user session
        user = User(**existing_user)
        user.session_token = auth_data["session_token"]
        user.expires_at = datetime.now(timezone.utc) + timedelta(days=7)
        
        await db.users.update_one(
            {"emergent_user_id": auth_data["id"]},
            {"$set": user.dict()}
        )
    else:
        # Create new user
        user = User(
            emergent_user_id=auth_data["id"],
            email=auth_data["email"],
            name=auth_data["name"],
            picture=auth_data.get("picture"),
            session_token=auth_data["session_token"],
            expires_at=datetime.now(timezone.utc) + timedelta(days=7)
        )
        
        await db.users.insert_one(user.dict())
    
    # Set httpOnly cookie
    response.set_cookie(
        key="session_token",
        value=user.session_token,
        max_age=7 * 24 * 60 * 60,  # 7 days
        httponly=True,
        secure=True,
        samesite="none",
        path="/"
    )
    
    return {"message": "Session created successfully", "user": user.dict()}

@api_router.get("/auth/me")
async def get_current_user_info(user: User = Depends(require_auth)):
    """Get current user information"""
    return user

@api_router.post("/auth/logout")
async def logout(request: Request, response: Response, user: User = Depends(require_auth)):
    """Logout current user"""
    await db.users.delete_one({"id": user.id})
    response.delete_cookie("session_token", path="/")
    return {"message": "Logged out successfully"}

# Google Calendar Integration
class GoogleCalendarService:
    def __init__(self):
        self.client_id = os.environ['GOOGLE_CLIENT_ID']
        self.client_secret = os.environ['GOOGLE_CLIENT_SECRET']
        self.redirect_uri = os.environ['GOOGLE_REDIRECT_URI']
        self.scopes = ['https://www.googleapis.com/auth/calendar']
    
    def get_auth_url(self, user_id: str):
        """Get Google OAuth authorization URL"""
        flow = Flow.from_client_config(
            {
                "web": {
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": [self.redirect_uri]
                }
            },
            scopes=self.scopes
        )
        flow.redirect_uri = self.redirect_uri
        
        auth_url, _ = flow.authorization_url(
            access_type='offline',
            include_granted_scopes='true',
            state=user_id
        )
        
        return auth_url
    
    async def exchange_code(self, code: str, user_id: str):
        """Exchange authorization code for tokens"""
        flow = Flow.from_client_config(
            {
                "web": {
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": [self.redirect_uri]
                }
            },
            scopes=self.scopes
        )
        flow.redirect_uri = self.redirect_uri
        
        try:
            flow.fetch_token(code=code)
            credentials = flow.credentials
            
            # Get user info from Google
            service = build('oauth2', 'v2', credentials=credentials)
            user_info = service.userinfo().get().execute()
            
            # Store connected account
            connected_account = ConnectedAccount(
                user_id=user_id,
                account_type='google',
                account_email=user_info['email'],
                account_name=user_info['name'],
                access_token=credentials.token,
                refresh_token=credentials.refresh_token,
                expires_at=credentials.expiry if credentials.expiry else datetime.now(timezone.utc) + timedelta(hours=1)
            )
            
            # Check if account already exists
            existing = await db.connected_accounts.find_one({
                "user_id": user_id,
                "account_email": user_info['email'],
                "account_type": "google"
            })
            
            if existing:
                # Update existing account
                await db.connected_accounts.update_one(
                    {"id": existing["id"]},
                    {"$set": connected_account.dict()}
                )
            else:
                # Create new account
                await db.connected_accounts.insert_one(connected_account.dict())
            
            return connected_account
        
        except Exception as e:
            logger.error(f"Google token exchange failed: {str(e)}")
            raise HTTPException(status_code=400, detail="Failed to exchange code for tokens")
    
    async def get_events(self, account: ConnectedAccount, max_results: int = 50):
        """Fetch calendar events from Google Calendar"""
        try:
            credentials = Credentials(
                token=account.access_token,
                refresh_token=account.refresh_token,
                client_id=self.client_id,
                client_secret=self.client_secret
            )
            
            service = build('calendar', 'v3', credentials=credentials)
            
            # Get events from primary calendar
            now = datetime.now(timezone.utc).isoformat()
            events_result = service.events().list(
                calendarId='primary',
                timeMin=now,
                maxResults=max_results,
                singleEvents=True,
                orderBy='startTime'
            ).execute()
            
            events = events_result.get('items', [])
            
            calendar_events = []
            for event in events:
                start = event['start'].get('dateTime', event['start'].get('date'))
                end = event['end'].get('dateTime', event['end'].get('date'))
                
                # Parse datetime
                if 'T' in start:
                    start_dt = datetime.fromisoformat(start.replace('Z', '+00:00'))
                else:
                    start_dt = datetime.strptime(start, '%Y-%m-%d').replace(tzinfo=timezone.utc)
                
                if 'T' in end:
                    end_dt = datetime.fromisoformat(end.replace('Z', '+00:00'))
                else:
                    end_dt = datetime.strptime(end, '%Y-%m-%d').replace(tzinfo=timezone.utc)
                
                attendees = []
                if 'attendees' in event:
                    attendees = [attendee.get('email', '') for attendee in event['attendees']]
                
                calendar_event = CalendarEvent(
                    external_id=event['id'],
                    user_id=account.user_id,
                    account_id=account.id,
                    account_type='google',
                    title=event.get('summary', 'No Title'),
                    description=event.get('description', ''),
                    start_time=start_dt,
                    end_time=end_dt,
                    location=event.get('location', ''),
                    attendees=attendees
                )
                
                calendar_events.append(calendar_event)
            
            return calendar_events
        
        except Exception as e:
            logger.error(f"Failed to fetch Google Calendar events: {str(e)}")
            return []

# Microsoft Graph Integration
class MicrosoftGraphService:
    def __init__(self):
        self.client_id = os.environ['MICROSOFT_CLIENT_ID']
        self.client_secret = os.environ['MICROSOFT_CLIENT_SECRET']
        self.tenant_id = os.environ.get('MICROSOFT_TENANT_ID', 'common')
        self.redirect_uri = os.environ['MICROSOFT_REDIRECT_URI']
        self.scopes = ['https://graph.microsoft.com/Calendars.ReadWrite', 'https://graph.microsoft.com/User.Read']
        
        self.app = ConfidentialClientApplication(
            client_id=self.client_id,
            client_credential=self.client_secret,
            authority=f"https://login.microsoftonline.com/{self.tenant_id}"
        )
    
    def get_auth_url(self, user_id: str):
        """Get Microsoft OAuth authorization URL"""
        auth_url = self.app.get_authorization_request_url(
            scopes=self.scopes,
            redirect_uri=self.redirect_uri,
            state=user_id
        )
        return auth_url
    
    async def exchange_code(self, code: str, user_id: str):
        """Exchange authorization code for tokens"""
        try:
            result = self.app.acquire_token_by_authorization_code(
                code=code,
                scopes=self.scopes,
                redirect_uri=self.redirect_uri
            )
            
            if "access_token" not in result:
                raise HTTPException(status_code=400, detail=result.get("error_description", "Token exchange failed"))
            
            # Get user info from Microsoft Graph
            headers = {"Authorization": f"Bearer {result['access_token']}"}
            async with httpx.AsyncClient() as client:
                user_response = await client.get(
                    "https://graph.microsoft.com/v1.0/me",
                    headers=headers
                )
                
                if user_response.status_code != 200:
                    raise HTTPException(status_code=400, detail="Failed to get user info from Microsoft")
                
                user_info = user_response.json()
            
            # Store connected account
            connected_account = ConnectedAccount(
                user_id=user_id,
                account_type='microsoft',
                account_email=user_info['userPrincipalName'],
                account_name=user_info['displayName'],
                access_token=result['access_token'],
                refresh_token=result.get('refresh_token'),
                expires_at=datetime.now(timezone.utc) + timedelta(seconds=result.get('expires_in', 3600))
            )
            
            # Check if account already exists
            existing = await db.connected_accounts.find_one({
                "user_id": user_id,
                "account_email": user_info['userPrincipalName'],
                "account_type": "microsoft"
            })
            
            if existing:
                # Update existing account
                await db.connected_accounts.update_one(
                    {"id": existing["id"]},
                    {"$set": connected_account.dict()}
                )
            else:
                # Create new account
                await db.connected_accounts.insert_one(connected_account.dict())
            
            return connected_account
        
        except Exception as e:
            logger.error(f"Microsoft token exchange failed: {str(e)}")
            raise HTTPException(status_code=400, detail="Failed to exchange code for tokens")
    
    async def get_events(self, account: ConnectedAccount, max_results: int = 50):
        """Fetch calendar events from Microsoft Graph"""
        try:
            headers = {"Authorization": f"Bearer {account.access_token}"}
            
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"https://graph.microsoft.com/v1.0/me/events?$top={max_results}&$orderby=start/dateTime",
                    headers=headers
                )
                
                if response.status_code != 200:
                    logger.error(f"Microsoft Graph API error: {response.text}")
                    return []
                
                data = response.json()
                events = data.get('value', [])
            
            calendar_events = []
            for event in events:
                start_dt = datetime.fromisoformat(event['start']['dateTime'])
                end_dt = datetime.fromisoformat(event['end']['dateTime'])
                
                attendees = []
                if 'attendees' in event:
                    attendees = [attendee['emailAddress']['address'] for attendee in event['attendees'] if attendee.get('emailAddress')]
                
                calendar_event = CalendarEvent(
                    external_id=event['id'],
                    user_id=account.user_id,
                    account_id=account.id,
                    account_type='microsoft',
                    title=event.get('subject', 'No Title'),
                    description=event.get('body', {}).get('content', ''),
                    start_time=start_dt,
                    end_time=end_dt,
                    location=event.get('location', {}).get('displayName', ''),
                    attendees=attendees
                )
                
                calendar_events.append(calendar_event)
            
            return calendar_events
        
        except Exception as e:
            logger.error(f"Failed to fetch Microsoft Calendar events: {str(e)}")
            return []

# Initialize services
google_service = GoogleCalendarService()
microsoft_service = MicrosoftGraphService()

# Google Calendar Endpoints
@api_router.get("/auth/google")
async def google_auth(user: User = Depends(require_auth)):
    """Initiate Google OAuth flow"""
    auth_url = google_service.get_auth_url(user.id)
    return {"auth_url": auth_url}

@api_router.get("/auth/google/callback")
async def google_callback(code: str, state: str):
    """Handle Google OAuth callback"""
    try:
        connected_account = await google_service.exchange_code(code, state)
        return RedirectResponse(url=f"https://schedulebridge.preview.emergentagent.com/?connected=google")
    except Exception as e:
        logger.error(f"Google callback error: {str(e)}")
        return RedirectResponse(url=f"https://schedulebridge.preview.emergentagent.com/?error=google_auth_failed")

# Microsoft Calendar Endpoints
@api_router.get("/auth/microsoft")
async def microsoft_auth(user: User = Depends(require_auth)):
    """Initiate Microsoft OAuth flow"""
    auth_url = microsoft_service.get_auth_url(user.id)
    return {"auth_url": auth_url}

@api_router.get("/auth/microsoft/callback")
async def microsoft_callback(code: str, state: str):
    """Handle Microsoft OAuth callback"""
    try:
        connected_account = await microsoft_service.exchange_code(code, state)
        return RedirectResponse(url=f"https://schedulebridge.preview.emergentagent.com/?connected=microsoft")
    except Exception as e:
        logger.error(f"Microsoft callback error: {str(e)}")
        return RedirectResponse(url=f"https://schedulebridge.preview.emergentagent.com/?error=microsoft_auth_failed")

# Account Management Endpoints
@api_router.get("/accounts")
async def get_connected_accounts(user: User = Depends(require_auth)):
    """Get all connected accounts for current user"""
    accounts = await db.connected_accounts.find({"user_id": user.id}).to_list(100)
    return [ConnectedAccount(**account) for account in accounts]

@api_router.delete("/accounts/{account_id}")
async def disconnect_account(account_id: str, user: User = Depends(require_auth)):
    """Disconnect a connected account"""
    result = await db.connected_accounts.delete_one({
        "id": account_id,
        "user_id": user.id
    })
    
    if result.deleted_count == 0:
        raise HTTPException(status_code=404, detail="Account not found")
    
    # Also delete related events and alerts
    await db.calendar_events.delete_many({"account_id": account_id})
    await db.alerts.delete_many({"account_id": account_id})
    
    return {"message": "Account disconnected successfully"}

# Calendar Events Endpoints
@api_router.get("/events")
async def get_calendar_events(user: User = Depends(require_auth)):
    """Get unified calendar events from all connected accounts"""
    # Get all connected accounts
    accounts = await db.connected_accounts.find({"user_id": user.id}).to_list(100)
    
    all_events = []
    
    for account_doc in accounts:
        account = ConnectedAccount(**account_doc)
        
        if account.account_type == 'google':
            events = await google_service.get_events(account)
        elif account.account_type == 'microsoft':
            events = await microsoft_service.get_events(account)
        else:
            continue
        
        for event in events:
            # Store/update event in database
            existing_event = await db.calendar_events.find_one({
                "external_id": event.external_id,
                "account_id": event.account_id
            })
            
            event_dict = event.dict()
            
            if existing_event:
                event_dict["updated_at"] = datetime.now(timezone.utc)
                await db.calendar_events.update_one(
                    {"id": existing_event["id"]},
                    {"$set": event_dict}
                )
                event.id = existing_event["id"]
            else:
                await db.calendar_events.insert_one(event_dict)
            
            all_events.append(event)
    
    # Sort events by start time
    all_events.sort(key=lambda x: x.start_time)
    
    return all_events

@api_router.post("/events/{event_id}/alerts")
async def create_event_alert(
    event_id: str,
    alert_data: dict,
    user: User = Depends(require_auth)
):
    """Create an alert for a calendar event"""
    # Verify event belongs to user
    event = await db.calendar_events.find_one({
        "id": event_id,
        "user_id": user.id
    })
    
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    
    # Parse alert time
    alert_time_str = alert_data.get("alert_time")
    if not alert_time_str:
        raise HTTPException(status_code=400, detail="alert_time is required")
    
    alert_time = datetime.fromisoformat(alert_time_str)
    
    alert = Alert(
        user_id=user.id,
        account_id=event["account_id"],
        event_id=event_id,
        alert_time=alert_time,
        message=alert_data.get("message", f"Reminder: {event['title']}")
    )
    
    await db.alerts.insert_one(alert.dict())
    
    return alert

@api_router.get("/alerts")
async def get_user_alerts(user: User = Depends(require_auth)):
    """Get all alerts for current user"""
    alerts = await db.alerts.find({"user_id": user.id}).to_list(100)
    return [Alert(**alert) for alert in alerts]

# Sync endpoint to refresh all calendars
@api_router.post("/sync")
async def sync_calendars(user: User = Depends(require_auth)):
    """Manually sync all connected calendars"""
    # This endpoint triggers a fresh fetch of all calendar events
    return await get_calendar_events(user)

# Health check endpoints
@api_router.get("/")
async def root():
    return {"message": "Calendar Bridge API is running"}

@api_router.get("/health")
async def health_check():
    return {"status": "healthy", "service": "Calendar Bridge API"}

# Include the router in the main app
app.include_router(api_router)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_credentials=True,
    allow_origins=os.environ.get('CORS_ORIGINS', '*').split(','),
    allow_methods=["*"],
    allow_headers=["*"],
)

@app.on_event("shutdown")
async def shutdown_db_client():
    client.close()