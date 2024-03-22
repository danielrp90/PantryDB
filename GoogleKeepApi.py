import gkeepapi
import configparser
import os
import datetime
from typing import Tuple, List

class GoogleKeep:
    """
    A class to interact with Google Keep.

    Attributes:
        api (gkeepapi.Keep): An instance of the gkeepapi.Keep class.
    """

    def __init__(self, email=None, password=None):
        """
        Initialize the GoogleKeep object.

        Args:
            email (str): The email address to use for logging in.
            password (str): The password to use for logging in.
        """
        config = configparser.ConfigParser()
        config_file = os.path.join(os.path.dirname(__file__), 'config.ini')
        config.read(config_file)
        if not email:
            self.email = config['GoogleKeep']['email']
        if not password:
            self.password = config['GoogleKeep']['password']
        self.keep = gkeepapi.Keep()
        

    def login(self, email=None, password=None):
        """
        Log in to Google Keep.

        Args:
            email (str): The email address to use for logging in. Defaults to self.email.
            password (str): The password to use for logging in. Defaults to self.password.

        Returns:
            bool: True if the login was successful, False otherwise.
        """
        if email is None:
            email = self.email
        if password is None:
            password = self.password
        success = self.keep.login(email, password)
        if not success:
            raise Exception("Login failed")
        else:
            return True
        
    def get_list(self, list_name):
        notes = self.keep.all()
        id = None
        for note in notes:
            if note.title == list_name:
                if note.trashed:
                    note.untrash()
                note.sort_items()
                self.keep.sync()
                return note.id
            
        new_note = self.keep.createList(list_name)
        self.keep.sync()
        return new_note.id
    
    
    def parse_list(self, note_id: str) -> Tuple[List[str], List[str], str]:
        """
        Get the contents of the "Grocery list" note.

        Parameters:
        note_id (str): The ID of the note to parse.

        Returns:
        tuple: A tuple containing three elements:
            1. A list of checked items.
            2. A list of unchecked items.
            3. The updated timestamp of the note.
        """
        if not self.keep or not note_id:
            raise ValueError("Invalid input")

        list_var = self.keep.get(note_id)

        if not list_var:
            raise ValueError(f"Note with ID {note_id} not found")

        checked_items = []
        unchecked_items = []
        updated_timestamp = None

        if list_var:
            for item in list_var.items:
                if len(item.subitems) == 0:
                    if item.checked:
                        checked_items.append(item.text)
                    else:
                        unchecked_items.append(item.text)

            updated_timestamp = list_var.timestamps.updated
            updated_timestamp = updated_timestamp.strftime('%Y-%m-%d %H:%M:%S')

        return checked_items, unchecked_items, updated_timestamp
    
    def modify_list(self, list_id, add_items=None, remove_items=None):
        """
        Modify a Google Keep list by adding or removing items.

        Args:
            keep (gkeepapi.Keep): The Google Keep object.
            list_id (str): The ID of the list to modify.
            add_items (list): A list of items to add to the list.
            remove_items (list): A list of items to remove from the list.

        Returns:
            None
        """
        note = self.keep.get(list_id)
        if add_items:
            for item in add_items:
                note.add(text=item, checked=False)
        if remove_items:
            for item in remove_items:
                list_item = next((x for x in note.items if x.text == item), None)
                if list_item:
                    list_item.delete()
        self.keep.sync()
        
    def remove_checked_items(self, note_id):
        """
        Remove checked items from a note.

        Args:
            note_id (str): The id of the note.
        Return:
            None
        """
        note = self.keep.get(note_id)
        for item in [item for item in note.items if item.checked]:
            item.delete()
        self.keep.sync()
        
        
    def remove_all_items(self, note_id):
        """
        Remove all items from a note.

        Args:
            note_id (str): The id of the note.
        Return:
            None
        """
        note = self.keep.get(note_id)
        for item in note.items:
            item.delete()
        self.keep.sync()
        
    def format_list(self, list_name, formatted_list):
        """
        Format a list with categories and subitems.

        Args:
            list_name (str): The name of the list to create.
            categories (list): A list of categories to add to the list.
            subitems (list): A list of subitems to add to the categories.

        Returns:
            None
        """
         # Get the list ID
        list_id = self.get_list(list_name)
        self.remove_all_items(list_id)
        note_object = self.keep.get(list_id)
        # Add categories to the list
        for category, subitems in formatted_list.items():
            if not any(item.text == category for item in note_object.items):
                note_object.add(text=category, checked=False)
            # Add subitems to the categories
            for subitem in subitems:
                sub_item = note_object.add(text=subitem['id'], checked=False)
                item = next(item for item in note_object.items if item.text == category)
                item.indent(sub_item)
        # Sync the changes
        note_object.sort_items()
        self.keep.sync()
        return self.parse_list(list_id)
        
        
        
        
        
def main():
    """
    Demonstrate how to use the GoogleKeep class.
    Searches Grocery List 
    Parses List
    Updates Pantry List
    """
    gk = GoogleKeep()
    logged_in = gk.login()
    if logged_in:
        list_id = gk.get_list("test")
        checked_items, unchecked_item, timestamp = gk.parse_list(list_id)
        formatted_list = {}
        formatted_list['Baking Goods'] = [{'id': 'Brown sugar', 'description': 'Wholesome Sweeteners Organic Light Brown Sugar', 'price': float('0.00'), 'size': '1', 'stock': None, 'price_per_size': float('0.00')}, {'id': 'Rice vinegar', 'description': 'Nakano Rice Vinegar - Vinegar - Case of 6 - 12 Fl oz.', 'price': float('0.00'), 'size': '1', 'stock': 'HIGH', 'price_per_size': float('0.00')}, {'id': 'Rye flour', 'description': 'King Arthur Flour Unbleached Bread Flour', 'price': float('0.00'), 'size': '5 lb', 'stock': 'HIGH', 'price_per_size': float('0.00')}]
        formatted_list['Other'] = [{'id': 'Brown sugar', 'description': 'Wholesome Sweeteners Organic Light Brown Sugar', 'price': float('0.00'), 'size': '1', 'stock': None, 'price_per_size': float('0.00')}, {'id': 'Rice vinegar', 'description': 'Nakano Rice Vinegar - Vinegar - Case of 6 - 12 Fl oz.', 'price': float('0.00'), 'size': '1', 'stock': 'HIGH', 'price_per_size': float('0.00')}, {'id': 'Rye flour', 'description': 'King Arthur Flour Unbleached Bread Flour', 'price': float('0.00'), 'size': '5 lb', 'stock': 'HIGH', 'price_per_size': float('0.00')}]
        gk.format_list("test", formatted_list)













if __name__ == "__main__":
    main()